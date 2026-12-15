"""BlueTTS (github.com/maxmelichov/BlueTTS): fast open-source Hebrew and English voices, on the processor, or on
an NVIDIA GPU when the GPU build of ONNX Runtime is installed (gpu.py).

Models come from Hugging Face at a fixed revision; the named voices (noa, lily, daniel, adam) are small style
files in the BlueTTS repository, fetched at the commit the package is installed from.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx
import numpy as np

from ..audio import resample
from ..numbers import JOIN, VERSION, prepare_numbers, repair_words
from ..pronunciation import Pronunciations, corrected_processor
from ..text import PAUSE_CLAUSE, PAUSE_SENTENCE, groups, strip_niqqud, tag_latin

log = logging.getLogger(__name__)

_JOINED = re.compile(r"([ובכלמשה]{1,3})" + JOIN + r"\s*(【?)")

MODEL_REPO = "notmax123/BlueTTS2.5-onnx"
MODEL_REVISION = "468da64b4a51795a7594a3637727dbaf876b6df2"
REPO_COMMIT = "0e38dbf08ed53f85863d1eab092bd9572c53a503"  # keep in step with pyproject.toml
STEPS = 32  # refinement steps: more is smoother and slower
# Text goes to BlueTTS in sentence groups of at most this many letters; a longer sentence is cut at commas, then at
# spaces. BlueTTS splits only at . ! and ?, and its model says at most about 15 seconds at once: 100 letters took
# 7.5 s, 150 took 10.7 s, but 300 were squeezed into 15 s and 400 into 15.7 s, rushed and with whole words lost
# (Whisper heard "יצאה ילדים" for "יצאו שלושה ילדים"). 160 letters are about 11 s at normal speed. Its model also
# takes at most 1,000 sounds and its Hebrew letters-to-sounds model at most 2,046 letters; Sapiens has sentences of
# 1,800 letters without a full stop.
PIECE_CHARS = 160
# On the GPU each refinement step is about 2,000 small operations, and handing them to the GPU one by one took longer
# than the GPU took to do them: replayed from a recorded CUDA graph a step takes 3-8 ms instead of 40. A graph has
# fixed sizes, so the text is padded to a multiple of TEXT_STEP (masked: the same sound) and the audio length is
# rounded up to at most about 1/LENGTH_ROUNDING longer (padding it instead changed the end of each piece). Each graph
# keeps about 6.5 MB of GPU memory; sizes past MAX_GRAPHS run the plain way.
TEXT_STEP = 64
LENGTH_ROUNDING = 50
MAX_GRAPHS = 400


class BlueEngine:
    name = "blue"
    group_chars = 0
    _ahead = None

    def __init__(self, models: Path):
        from blue_onnx import load_text_to_speech
        from huggingface_hub import snapshot_download

        self.dir = models / "blue"
        onnx_dir = self.dir / "onnx"
        # Checked once: the download takes locks inside the folder, which is read-only in the server image.
        complete = onnx_dir / f".complete-{MODEL_REVISION}"
        if not complete.is_file():
            snapshot_download(MODEL_REPO, revision=MODEL_REVISION, local_dir=onnx_dir)
            complete.touch()
        gpu = _load_on_gpu(str(onnx_dir))
        self.tts = gpu or load_text_to_speech(str(onnx_dir))
        self.pronunciations = Pronunciations.load()
        self.tts.g2p = corrected_processor(self.tts.g2p, self.pronunciations)
        # On the GPU the letters-to-sounds step on the processor took as long as the voice itself: it runs for the
        # next piece while the GPU reads this one, on one thread of its own (espeak is not thread-safe).
        if gpu:
            self._ahead = _Ahead(self.tts.g2p)
        self.cache_key = VERSION + ":" + self.pronunciations.fingerprint
        self.rate = self.tts.sample_rate
        self._styles: dict[str, object] = {}

    def style(self, voice: str):
        if voice not in self._styles:
            from blue_onnx import load_voice_style

            path = self.dir / "voices" / f"{voice}.json"
            if not path.is_file():
                url = f"https://raw.githubusercontent.com/maxmelichov/BlueTTS/{REPO_COMMIT}/voices/{voice}.json"
                res = httpx.get(url, timeout=60, follow_redirects=True)
                res.raise_for_status()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(res.content)
            self._styles[voice] = load_voice_style([str(path)])
        return self._styles[voice]

    def synthesize(self, text: str, lang: str, voice: str, speed: float, quality: str) -> np.ndarray:
        from blue_onnx import limit_peak

        if lang == "he":  # English goes through espeak, which reads numbers well (and years as years)
            text = spell_out(strip_niqqud(text))  # before cutting: spelled-out numbers take room
        pieces = []
        for piece in groups(text, PIECE_CHARS):
            if piece.count("【") != piece.count("】"):  # cut inside a number marked to be read slowly
                from blue_onnx.text_norm import strip_slow_markers

                piece = strip_slow_markers(piece).replace("【", "").replace("】", "")
            pieces.append(piece)
        parts: list[np.ndarray] = []
        for i, piece in enumerate(pieces):
            if parts:
                pause = PAUSE_SENTENCE if pieces[i - 1].rstrip("\"'”’)]").endswith((".", "!", "?", "…", ":", ";")) else PAUSE_CLAUSE
                parts.append(np.zeros(int(pause * self.rate), dtype=np.float32))
            if self._ahead:
                self._ahead.prepare([tag_latin(p) if lang == "he" else p for p in pieces[i:i + 2]], lang)
            audio, _ = self.tts(tag_latin(piece) if lang == "he" else piece, lang=lang, style=self.style(voice), total_step=STEPS,
                                speed=speed, cfg_scale=4.0, silence_duration=PAUSE_SENTENCE)
            audio = np.asarray(audio, dtype=np.float32)
            parts.append(audio[0] if audio.ndim == 2 else audio)
        return resample(limit_peak(np.concatenate(parts)), self.rate)


def spell_out(text: str) -> str:
    """Hebrew numbers in words that agree with what they count, keeping their prefixes (כ-70,000 is כשבעים אלף),
    and units, abbreviations and OCR hyphens as the narrator says them, then BlueTTS's own normalizer for dates,
    times, codes and the remaining numbers."""
    from blue_onnx.text_norm import prepare_text_for_synthesis

    text = prepare_text_for_synthesis(prepare_numbers(repair_words(text)), lang="he")
    return _JOINED.sub(r"\2\1", text).replace(JOIN, "")


def _load_on_gpu(onnx_dir: str):
    """BlueTTS with its models on the GPU (see gpu.py), or None to run it on the processor. BlueTTS's own GPU
    switch is not finished, so this builds the model the way its load_text_to_speech does, with the GPU."""
    import blue_onnx as b
    import onnxruntime as ort

    from ..gpu import providers

    gpu = providers()
    if gpu is None:
        return None
    opts = ort.SessionOptions()
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.inter_op_num_threads = 1
    sessions = list(b.load_onnx_all(onnx_dir, opts, gpu))
    if "CUDAExecutionProvider" not in sessions[2].get_providers():  # the CUDA libraries did not load
        log.warning("BlueTTS could not use the GPU; it runs on the processor")
        return None
    log.info("BlueTTS runs on the GPU")
    sessions[2] = _Graphs(str(Path(onnx_dir) / "vector_estimator.onnx"), opts, sessions[2])
    u_text, u_ref = b.load_uncond(onnx_dir)
    tts = b.TextToSpeech(b.load_cfgs(onnx_dir), b.load_text_processor(onnx_dir), *sessions, g2p=b.TextProcessor(None),
                         u_text=u_text, u_ref=u_ref, latent_stats=b.load_latent_stats(onnx_dir))
    return _round_lengths(tts)


def _round_up(n: int, step: int) -> int:
    return -(-n // step) * step


def _round_lengths(tts):
    """Audio lengths rounded up, so that a few CUDA graphs serve every piece (see LENGTH_ROUNDING)."""
    import blue_onnx as b

    sample = tts.sample_noisy_latent
    frame = tts.base_chunk_size * tts.chunk_compress_factor

    def rounded(duration):
        frames = b.latent_frames_for_duration(float(duration.max()), tts.sample_rate, tts.base_chunk_size, tts.chunk_compress_factor)
        frames = _round_up(frames, max(1, frames // LENGTH_ROUNDING))
        return sample(np.full_like(duration, frames * frame / tts.sample_rate))

    tts.sample_noisy_latent = rounded
    return tts


class _Graphs:
    """BlueTTS's vector estimator replayed from a CUDA graph for each input size (see TEXT_STEP)."""

    def __init__(self, path: str, opts, plain):
        import onnxruntime as ort

        from ..gpu import CUDA_OPTIONS

        self.plain = plain
        self.session = ort.InferenceSession(path, sess_options=opts, providers=[("CUDAExecutionProvider", {**CUDA_OPTIONS, "enable_cuda_graph": "1"})])
        self.graphs: dict[tuple, _Graph] = {}

    def get_inputs(self):
        return self.plain.get_inputs()

    def get_providers(self):
        return self.plain.get_providers()

    def run(self, names, feed: dict):
        text = feed["text_emb"].shape[2]
        text = _round_up(text, TEXT_STEP) if text > 1 else 1  # 1 is the unconditioned pass
        key = (feed["noisy_latent"].shape[2], text, feed["style_ttl"].shape[1])
        graph = self.graphs.get(key)
        if graph is None:
            if len(self.graphs) >= MAX_GRAPHS:
                return self.plain.run(names, feed)
            graph = self.graphs[key] = _Graph(self.session, feed, text, len(self.graphs) + 1)
        return [graph.run(feed)]


_TEXT_INPUTS = ("text_emb", "text_mask")


class _Graph:
    """One input size: the inputs and the output stay in the same GPU memory, which the graph was recorded with."""

    def __init__(self, session, feed: dict, text: int, number: int):
        import onnxruntime as ort

        self.session = session
        self.host = {k: np.zeros(v.shape[:-1] + (text,) if k in _TEXT_INPUTS else v.shape, np.float32) for k, v in feed.items()}
        self.inputs = {k: ort.OrtValue.ortvalue_from_numpy(v, "cuda", 0) for k, v in self.host.items()}
        self.output = ort.OrtValue.ortvalue_from_shape_and_type(feed["noisy_latent"].shape, np.float32, "cuda", 0)
        self.binding = session.io_binding()
        for name, value in self.inputs.items():
            self.binding.bind_ortvalue_input(name, value)
        self.binding.bind_ortvalue_output(session.get_outputs()[0].name, self.output)
        self.options = ort.RunOptions()
        self.options.add_run_config_entry("gpu_graph_id", str(number))

    def run(self, feed: dict) -> np.ndarray:
        for name, value in feed.items():
            if name in _TEXT_INPUTS:  # padded with zeros, which the mask leaves out
                padded = self.host[name]
                padded[..., value.shape[-1]:] = 0
                padded[..., :value.shape[-1]] = value
                value = padded
            self.inputs[name].update_inplace(np.ascontiguousarray(value, dtype=np.float32))
        self.session.run_with_iobinding(self.binding, self.options)
        return self.output.numpy()


class _Ahead:
    """Letters to sounds for the pieces to come, on a thread of its own, while the GPU reads the current piece."""

    def __init__(self, g2p):
        from concurrent.futures import ThreadPoolExecutor

        self.pool = ThreadPoolExecutor(1, thread_name_prefix="g2p")
        self.phonemize = g2p.phonemize
        self.pending: dict[tuple[str, str], object] = {}
        g2p.phonemize = self._phonemize

    def prepare(self, texts: list[str], lang: str) -> None:
        from blue_onnx.text_norm import split_slow_segments

        for text in texts:
            for segment, _slow in split_slow_segments(text):  # what BlueTTS hands its letters-to-sounds model
                if (segment, lang) not in self.pending:
                    self.pending[segment, lang] = self.pool.submit(self.phonemize, segment, lang)

    def _phonemize(self, text: str, lang: str = "he") -> str:
        future = self.pending.pop((text, lang), None) or self.pool.submit(self.phonemize, text, lang)
        return future.result()

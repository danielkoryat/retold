"""Serve local F5 speech requests over JSON lines, loading the GPU model once."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")
output = sys.stdout
sys.stdout = sys.stderr  # model progress must never corrupt the protocol
os.environ["HF_HOME"] = str(Path(__file__).resolve().parent / "f5-data" / "hf-cache")
os.environ["HF_HUB_OFFLINE"] = "1"

import importlib.resources as resources

import soundfile as sf
import torch
from omegaconf import OmegaConf
from phonikud_onnx import Phonikud
from f5_tts.model import DiT
from f5_tts.infer.utils_infer import infer_process, load_model, load_vocoder, preprocess_ref_audio_text
from f5_sample import load_wav, path, ref
import torchaudio

torchaudio.load = load_wav  # the installed Windows TorchCodec lacks FFmpeg shared DLLs


def load():
    if not torch.cuda.is_available():
        raise RuntimeError("F5-TTS Hebrew requires an NVIDIA GPU")
    vocalizer = Phonikud(path("thewh1teagle/phonikud-onnx", "phonikud-1.0.int8.onnx"))
    cfg = OmegaConf.load(str(resources.files("f5_tts").joinpath("configs/F5TTS_v1_Base.yaml"))).model.arch
    model = load_model(DiT, dict(cfg), path("Yzamari/f5tts-hebrew-v2", "model.safetensors"),
                       mel_spec_type="vocos", vocab_file=path("Yzamari/f5tts-hebrew-v2", "vocab.txt"),
                       device="cpu", use_ema=True)
    model.transformer.half()
    model = model.to("cuda")
    vocoder = load_vocoder("vocos", device="cpu").to("cuda")
    audio, transcript = ref("train", "17355769841973090536")
    audio, transcript = preprocess_ref_audio_text(audio, vocalizer.add_diacritics(transcript).replace("|", ""))
    return vocalizer, model, vocoder, audio, transcript


def main():
    state = None
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if state is None:
                state = load()
            vocalizer, model, vocoder, audio, transcript = state
            text = vocalizer.add_diacritics(request["text"]).replace("|", "")
            torch.manual_seed(0)
            steps = int(request.get("steps", 16))
            if steps not in (8, 12, 16):
                raise ValueError("Unsupported F5 sampling steps")
            wave, rate, _ = infer_process(audio, transcript, text, model, vocoder,
                                          mel_spec_type="vocos", nfe_step=steps, speed=float(request["speed"]),
                                          cfg_strength=2.0, device="cuda", cross_fade_duration=0.15)
            sf.write(request["output"], wave, rate)
            result = {"ok": True}
        except Exception as exc:  # send errors to the worker without corrupting its protocol
            traceback.print_exc()
            result = {"ok": False, "error": str(exc)}
        print(json.dumps(result, ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    main()

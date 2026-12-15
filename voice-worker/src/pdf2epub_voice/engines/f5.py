"""Run the local F5 Hebrew environment as a persistent audiobook engine."""
from __future__ import annotations

import atexit
import json
import os
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

from ..audio import NO_WINDOW, RATE, silence
from ..text import PAUSE_CLAUSE, PAUSE_SENTENCE, chunks, strip_niqqud

ROOT = Path(__file__).resolve().parents[4]
LAB = ROOT / "voice-lab"
PYTHON = LAB / ".venv-f5" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
RUNNER = LAB / "f5_worker.py"
DATA = LAB / "f5-data"
REFERENCE = DATA / "references" / "17355769841973090536.wav"


def available() -> bool:
    """Advertise this engine only where the tested local installation exists."""
    return (PYTHON.is_file() and RUNNER.is_file() and REFERENCE.is_file()
            and any(DATA.glob("hf-cache/hub/models--Yzamari--f5tts-hebrew-v2/snapshots/*/model.safetensors")))


class F5Engine:
    name = "f5"
    group_chars = 0
    cache_key = "f5-hebrew-v2-male-b-16steps-v1"

    def __init__(self):
        self.steps_override: int | None = None
        self.proc = subprocess.Popen(
            [str(PYTHON), "-X", "utf8", "-u", str(RUNNER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=NO_WINDOW,
        )
        atexit.register(self.close)

    def configure_job(self, work: Path) -> bool:
        """Honor a per-job speed request while keeping completed chapter checkpoints."""
        self.steps_override = 8 if (work / "f5-fast.request").is_file() else None
        return self.steps_override is not None

    def close(self) -> None:
        if self.proc.poll() is None and self.proc.stdin:
            self.proc.stdin.close()  # EOF releases the model and GPU when the worker exits

    def synthesize(self, text: str, lang: str, voice: str, speed: float, quality: str) -> np.ndarray:
        if voice != "male-b":
            raise ValueError("Unknown F5 voice")
        if quality not in ("standard", "balanced", "fast"):
            raise ValueError("Unknown F5 quality")
        steps = self.steps_override or {"standard": 16, "balanced": 12, "fast": 8}[quality]
        if lang == "he":
            # The Hebrew pronunciation model expects spelled-out numbers.
            from .blue import spell_out

            text = spell_out(strip_niqqud(text)).replace("【", "").replace("】", "")
        parts: list[np.ndarray] = []
        for piece in chunks(text, 140):
            if parts:
                parts.append(silence(PAUSE_SENTENCE if previous.endswith((".", "!", "?", "…")) else PAUSE_CLAUSE))
            with tempfile.TemporaryDirectory(prefix="pdf2epub-f5-") as tmp:
                output = Path(tmp) / "speech.wav"
                if self.proc.poll() is not None or not self.proc.stdin or not self.proc.stdout:
                    raise RuntimeError("The F5 voice process stopped; restart the voice worker")
                self.proc.stdin.write(json.dumps({"text": piece, "speed": speed, "steps": steps, "output": str(output)}, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
                if not line:
                    raise RuntimeError("The F5 voice process stopped without returning audio")
                result = json.loads(line)
                if not result.get("ok"):
                    raise RuntimeError(result.get("error", "F5 could not generate speech"))
                audio, rate = sf.read(output, dtype="float32")
                if rate != RATE or audio.ndim != 1 or not len(audio):
                    raise RuntimeError("F5 returned an invalid audio file")
                parts.append(audio)
            previous = piece.rstrip("\"'”’)]")
        return np.concatenate(parts) if parts else silence(0)

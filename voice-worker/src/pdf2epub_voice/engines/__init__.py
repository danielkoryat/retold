"""The voice engines. Each one turns a paragraph into mono samples at audio.RATE.

  blue        BlueTTS (open source): Hebrew and English, on the processor or an NVIDIA GPU (gpu.py).
  chatterbox  Chatterbox Multilingual (open source): Hebrew and English, on an NVIDIA GPU. Its voices are copied
              from a short BlueTTS recording of the voice of the same name.
  edge        Microsoft Edge's online read-aloud voices (an unofficial service).
  gemini      Gemini 3.8 Flash TTS (Google's Gemini API): expressive online narration; needs a Gemini API key, the
              book owner's own (it comes with the job) or this computer's.

The voices each engine offers must match the catalog the site shows (pdf2epub/voices.py).
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
from typing import Protocol

import numpy as np

log = logging.getLogger(__name__)

VOICES = {
    "deepdub": {"he": ["flavio", "dalia", "raquel"], "en": ["mario", "thomas"]},
    "gemini": {lang: ["narrator-m", "narrator-m2", "narrator-f", "charon", "sadaltager", "iapetus", "algieba", "sulafat", "kore"]
               for lang in ("he", "en")},
    "f5": {"he": ["male-b"]},
    "blue": {"he": ["noa", "lily", "daniel", "adam"], "en": ["noa", "lily", "daniel", "adam"]},
    "chatterbox": {"he": ["default", "noa", "lily", "daniel", "adam"], "en": ["default", "noa", "lily", "daniel", "adam"]},
    "edge": {"he": ["he-IL-HilaNeural", "he-IL-AvriNeural"],
             "en": ["en-US-AvaNeural", "en-US-AndrewNeural", "en-GB-SoniaNeural", "en-GB-RyanNeural"]},
}


# Engines made with the book owner's own API key, which the site sends with the job: engine -> the key's provider.
JOB_KEYS = {"gemini": "google"}


class Paused(Exception):
    """An online engine's usage limit lasts (a free tier's daily requests): the job should wait until resume_at
    (seconds since the epoch) rather than keep this worker busy waiting."""

    def __init__(self, resume_at: float, message: str):
        super().__init__(message)
        self.resume_at, self.message = resume_at, message


class Engine(Protocol):
    name: str
    group_chars: int  # read consecutive paragraphs together up to this many letters (0: one at a time)

    def synthesize(self, text: str, lang: str, voice: str, speed: float, quality: str) -> np.ndarray:
        """Speech for text, as float32 samples at audio.RATE."""
        ...


def installed() -> list[str]:
    """Engines whose software is installed (models are fetched when an engine is first used)."""
    names = []
    from ..deepdub_credentials import api_key as deepdub_key

    if deepdub_key():
        names.append("deepdub")
    names.append("gemini")  # with this computer's key (GEMINI_API_KEY) or the key that comes with a job
    from .f5 import available as f5_available

    if f5_available():
        names.append("f5")
    if importlib.util.find_spec("blue_onnx"):
        names.append("blue")
    if importlib.util.find_spec("chatterbox") and _cuda():
        names.append("chatterbox")
    if importlib.util.find_spec("edge_tts"):
        names.append("edge")
    return names


def _own_gemini_key() -> str:
    from ..deepdub_credentials import credential
    from .gemini import CREDENTIAL

    return credential(*CREDENTIAL)


def _cuda() -> bool:
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:  # noqa: BLE001 -- a broken torch install means no Chatterbox
        return False


class Engines:
    """Engines are loaded on first use and kept: loading a model takes seconds to a minute."""

    def __init__(self, models: Path, names: list[str]):
        self.models = models
        self.names = names
        self._loaded: dict[str, Engine] = {}

    def get(self, name: str, key: str = "") -> Engine:
        """The engine; for gemini with a job's own key, one instance per key (each has its own designed voices)."""
        if name not in self.names:
            raise RuntimeError(f"The {name} voice engine is not installed on this computer")
        if name == "gemini" and key and not _own_gemini_key():  # this computer's own key, if it has one, comes first
            import hashlib

            slot = f"gemini:{hashlib.sha256(key.encode()).hexdigest()[:16]}"
            if slot not in self._loaded:
                from .gemini import GeminiEngine

                self._loaded[slot] = GeminiEngine(self.models, key=key)
            return self._loaded[slot]
        if name not in self._loaded:
            log.info("Loading the %s voice engine", name)
            if name == "blue":
                from .blue import BlueEngine

                self._loaded[name] = BlueEngine(self.models)
            elif name == "chatterbox":
                from .chatterbox import ChatterboxEngine

                self._loaded[name] = ChatterboxEngine(self.models, lambda: self.get("blue"))
            elif name == "f5":
                from .f5 import F5Engine

                self._loaded[name] = F5Engine()
            elif name == "gemini":
                from .gemini import GeminiEngine

                self._loaded[name] = GeminiEngine(self.models)
            elif name == "deepdub":
                from .deepdub import DeepdubEngine

                self._loaded[name] = DeepdubEngine()
            else:
                from .edge import EdgeEngine

                self._loaded[name] = EdgeEngine()
        return self._loaded[name]

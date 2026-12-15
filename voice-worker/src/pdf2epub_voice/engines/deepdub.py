"""Deepdub eTTS: paid online voice generation through the REST API."""
from __future__ import annotations

import os
import time

import httpx
import numpy as np

from ..audio import decode, silence
from ..deepdub_credentials import api_key
from ..text import PAUSE_CLAUSE, PAUSE_SENTENCE, chunks

MODEL = "dd-etts-3.0"
ENDPOINTS = {"us": "https://restapi.deepdub.ai/api/v1/tts", "eu": "https://restapi.eu.deepdub.ai/api/v1/tts"}
# IDs from Deepdub's publicly documented voice presets, not account credentials.
PRESETS = {
    "flavio": ("f0c91054-ca6e-4ad6-831d-5fd7921ea944", "male"),
    "dalia": ("080d003b-7701-4a97-8723-62e6bed6cab9", "female"),
    "raquel": ("fb158c16-af06-4a90-abbe-3599c942dd66_prompt-V2-Spontaneous-Speech", "female"),
    "mario": ("bd1b00bb-be1c-4679-8eaa-0fcbfd4ff773", "male"),
    "thomas": ("50a537cf-1ec8-4714-b07e-c589ab76be4b", "male"),
}


class DeepdubEngine:
    name = "deepdub"
    group_chars = 0
    cache_key = "deepdub-dd-etts-3.0-v1"

    def __init__(self):
        self.key = api_key()
        if not self.key:
            raise RuntimeError("Deepdub API key is missing from Windows Credential Manager or DEEPDUB_API_KEY")
        region = os.environ.get("DEEPDUB_REGION", "us").strip().lower()
        if region not in ENDPOINTS:
            raise RuntimeError("DEEPDUB_REGION must be us or eu")
        self.url = ENDPOINTS[region]
        self.http = httpx.Client(timeout=httpx.Timeout(120, connect=20), follow_redirects=False)

    def synthesize(self, text: str, lang: str, voice: str, speed: float, quality: str) -> np.ndarray:
        if voice not in PRESETS:
            raise ValueError("Unknown Deepdub voice")
        if lang not in ("he", "en"):
            raise ValueError("Deepdub voice supports Hebrew and English")
        prompt, gender = PRESETS[voice]
        parts = []
        for piece in chunks(text, 450):
            if parts:
                parts.append(silence(PAUSE_SENTENCE if previous.endswith((".", "!", "?", "…")) else PAUSE_CLAUSE))
            payload = {"model": MODEL, "targetText": piece, "locale": "he-IL" if lang == "he" else "en-US",
                       "voicePromptId": prompt, "tempo": speed, "format": "mp3", "sampleRate": 24000,
                       "targetGender": gender}
            # Retry only explicit rate-limit rejections; a timed-out POST may already have been billed.
            for attempt in range(3):
                try:
                    response = self.http.post(self.url, headers={"x-api-key": self.key}, json=payload)
                except httpx.RequestError as exc:
                    raise RuntimeError("Deepdub request failed or timed out; it was not retried") from exc
                if response.status_code != 429 or attempt == 2:
                    break
                time.sleep(2 ** attempt)
            if response.status_code != 200:
                descriptions = {401: "API key was rejected", 402: "account has insufficient credits",
                                403: "account limit or permissions prevented generation", 429: "rate limit exceeded"}
                detail = descriptions.get(response.status_code, f"service returned HTTP {response.status_code}")
                raise RuntimeError(f"Deepdub {detail}")
            if not response.content or "json" in response.headers.get("content-type", "").lower():
                raise RuntimeError("Deepdub did not return audio")
            audio = decode(response.content)
            if not len(audio):
                raise RuntimeError("Deepdub returned empty audio")
            parts.append(audio)
            previous = piece.rstrip("\"'”’)]")
        return np.concatenate(parts) if parts else silence(0)

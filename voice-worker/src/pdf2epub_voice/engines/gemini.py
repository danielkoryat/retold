"""Gemini 3.8 Flash TTS (Google's Gemini API): expressive online narration in Hebrew and English.

Book text is sent to Google. The key is the book owner's own, sent with the job by the site (the public site's users
paste their Google AI Studio key), else GEMINI_API_KEY or the Windows credential "pdf2epub/gemini". On the
free tier Google may use what is sent to improve its products, and the requests a project may make per minute and
per day are limited (the limits are shown per project in Google AI Studio).

A book is many requests, so this engine is built to be stopped and to wait:
  * every passage it has made is kept on disk under its text, voice and style, so a chapter that stopped half way
    (a limit, a restart) does not ask Google for the same passage again;
  * a rate limit is waited out: the pause Google asks for, or, when the day's requests are used up, until Google's
    day starts again (midnight Pacific time). While it waits it tells the reader it is alive, so the stall watchdog
    does not restart the worker, and it says why in the job's log. Reading a job (pause_long), a wait longer than
    PAUSE_AFTER is not waited here: it raises Paused, and the site holds the job until the limit resets, so the
    worker can read other people's books meanwhile.

Voices: the narrators "narrator-m", "narrator-m2" and "narrator-f" are custom voices designed (Gemini voice design)
from a description of a native Israeli audiobook narrator; they are created in the key's project on first use and
their ids are kept in models/gemini/voices.json. The others are Gemini's prebuilt voices, which speak Hebrew too.

Reading direction: narrator-m and narrator-f keep the one direction they were made with. The other voices get a
base direction for long listening (steady pace, natural intonation, no drama, no announcer cadence) and a part
for the book's genre (fiction, thriller, nonfiction, or a neutral one), which the reader sets from the script.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import logging
import random
import re
import time
from collections.abc import Callable
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import soundfile as sf

from ..audio import RATE, change_tempo, resample, silence
from ..deepdub_credentials import credential
from ..text import expected_seconds

log = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com/v1beta"
MODEL = "gemini-3.8-flash-tts"
CREDENTIAL = ("pdf2epub/gemini", "GEMINI_API_KEY")
# The first designed narrators keep the direction they were made with (one for every book), so their audiobooks can
# be compared with the newer ones and their cached passages stay valid.
STYLE = {
    "he": "Narrate in fluent, native Israeli Hebrew as a professional audiobook narrator: clear, warm and engaged, "
          "a natural pace, with correct Hebrew pronunciation and stress. Read the text exactly as written.",
    "en": "Narrate as a professional audiobook narrator: clear, warm and engaged, a natural pace. Read the text "
          "exactly as written.",
}
LEGACY_STYLE_VOICES = {"narrator-m", "narrator-f"}

# The other voices: the voice itself (who speaks) is fixed by the voice; how it reads is directed per request, from a
# base that holds for every book and a part for the book's genre (narration.genre_of). The base asks for the same
# pace and energy throughout, since a book is read in many separate requests and each must match the others.
NARRATION = {
    "he": "Read aloud in natural, native Israeli Hebrew, as an experienced audiobook narrator reading a full-length book "
          "that people listen to for hours. A comfortable, unhurried, steady pace; natural Israeli intonation with "
          "correct stress, clearly pronounced but relaxed: do not over-articulate or stretch words. Not robotic and "
          "flat, not theatrical or overly dramatic, and not the cadence of a news presenter or announcer. Keep the "
          "same voice, pace and energy as the rest of the book. Read the text exactly as written, without adding, "
          "skipping or changing words.",
    "en": "Read aloud as an experienced audiobook narrator reading a full-length book that people listen to for hours. "
          "A comfortable, unhurried, steady pace; natural intonation, clearly pronounced but relaxed: do not "
          "over-articulate. Not robotic and flat, not theatrical or overly dramatic, and not the cadence of a news "
          "presenter or announcer. Keep the same voice, pace and energy as the rest of the book. Read the text exactly "
          "as written, without adding, skipping or changing words.",
}
GENRE_DIRECTION = {
    "fiction": "This is fiction: tell the story immersively. Let emotion vary naturally and with restraint as the "
               "scene changes. Dialogue should sound like real speech; tell the speakers apart subtly, through tone and "
               "rhythm, without putting on character voices.",
    "thriller": "This is a thriller: hold a controlled, quiet tension. Use well-placed pauses and atmosphere, and let "
                "emotion rise where the scene calls for it, without melodrama. Dialogue should sound like real speech, "
                "the speakers told apart subtly.",
    "nonfiction": "This is non-fiction: a clear, intelligent and engaged delivery, like someone explaining ideas they "
                  "find interesting to an attentive listener. Give gentle emphasis to the important ideas and let the "
                  "structure of the argument come through; conversational, not lecturing.",
    "": "Suit the delivery to the content naturally: read narrative passages as a story, and explanations clearly "
        "and conversationally.",
}

DESIGNED = {
    "narrator-m": ("male", "An Israeli man in his early 40s, a professional Hebrew audiobook narrator. Native Israeli "
                   "Hebrew accent, warm, rich mid-low voice, articulate and confident, engaging storyteller who sounds "
                   "genuinely interested in the ideas, natural relaxed pace."),
    "narrator-f": ("female", "An Israeli woman in her late 30s, a professional Hebrew audiobook narrator. Native Israeli "
                   "Hebrew accent, warm, clear and intelligent voice, expressive but calm, sounds like she is telling "
                   "you something fascinating, natural pace."),
    # Who speaks, only: how to read is left to the direction of each request.
    "narrator-m2": ("male", "An Israeli man of about 40, a native Hebrew speaker with a natural, educated Israeli accent. "
                    "A warm, rich, medium-deep voice with a smooth, rounded tone; grounded and relaxed, pleasant to "
                    "listen to for hours. Clear, unforced diction. Sounds like a thoughtful person reading to a listener "
                    "he respects, not like an announcer, a news presenter or an actor."),
}
PREBUILT = {"charon": "Charon", "sadaltager": "Sadaltager", "iapetus": "Iapetus", "algieba": "Algieba",
            "sulafat": "Sulafat", "kore": "Kore"}
# The free tier allows 10 requests a day, so a request carries as much as an answer safely holds: an answer is at
# most 16,384 audio tokens (about 11 minutes); 7,000 Hebrew letters are about 8 minutes.
GROUP_CHARS = 7000
PACIFIC = ZoneInfo("America/Los_Angeles")
# After a daily limit, the next day's requests start at a random time within this many hours of Google's reset,
# not at the same minute every day (Google's day runs midnight to midnight Pacific, so there is room left after it).
DAILY_SPREAD_HOURS = 12
PAUSE_AFTER = 15 * 60  # reading a job, a longer wait pauses the job instead (see Paused)
OUTAGE_PAUSES = (20, 60, 120, 300, 600, 900, 900)  # server errors and dropped connections: about 48 minutes in all


class Quota(Exception):
    def __init__(self, wait: float, daily: bool, detail: str):
        super().__init__(detail)
        self.wait, self.daily, self.detail = wait, daily, detail


class GeminiEngine:
    name = "gemini"
    group_chars = GROUP_CHARS
    merge_headings = True  # the book's opening, chapter titles and headings go in the passage, not requests of their own
    cache_key = f"{MODEL}-v1"

    def __init__(self, models: Path, http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], dt.datetime] | None = None, jitter: Callable[[], float] = random.random, key: str = ""):
        own = credential(*CREDENTIAL)
        self.key = key or own
        if not self.key:
            raise RuntimeError("No Google AI Studio key for this book: add your key in AI keys, then press Try again")
        # The designed narrators live in the key's Google project: each key keeps its own list of them.
        self.voices_file = "voices.json" if self.key == own else f"voices-{hashlib.sha256(self.key.encode()).hexdigest()[:16]}.json"
        self.pause_long = False  # set by the reader: long waits pause the job (Paused) instead of waiting here
        self.dir = models / "gemini"
        (self.dir / "cache").mkdir(parents=True, exist_ok=True)
        self.http = http or httpx.Client(timeout=httpx.Timeout(600, connect=30))
        self.sleep = sleep
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.jitter = jitter  # 0..1: where in the spread after the daily reset to start
        # Set by the reader: keepalive() while waiting, so the stall watchdog knows the engine is not stuck;
        # report(line) for the job's log.
        self.keepalive: Callable[[], None] = lambda: None
        self.report: Callable[[str], None] = lambda line: log.info("%s", line)
        # Set by the reader for each book: fiction | thriller | nonfiction | "" (narration.genre_of).
        self.genre = ""

    # -- voices ----------------------------------------------------------------------------------------------

    def voice_id(self, voice: str) -> str:
        if voice in PREBUILT:
            return PREBUILT[voice]
        if voice not in DESIGNED:
            raise ValueError(f"Unknown Gemini voice {voice!r}")
        path = self.dir / self.voices_file
        known = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if voice not in known:
            gender, description = DESIGNED[voice]
            body = {"store": True, "voice": {"model": MODEL, "type": "prompted", "display_name": f"pdf2epub {voice}",
                                             "gender": gender, "language_code": "he-IL", "prompted": {"input": description}}}
            known[voice] = self._post("/voices", body)["id"]
            path.write_text(json.dumps(known, indent=1), encoding="utf-8")
            log.info("Designed the Gemini voice %s: %s", voice, known[voice])
        return known[voice]

    # -- speech ----------------------------------------------------------------------------------------------

    def style(self, lang: str, voice: str) -> str:
        """The reading direction sent with every passage of a book: the same throughout, so the passages match."""
        if voice in LEGACY_STYLE_VOICES:
            return STYLE.get(lang, STYLE["en"])
        genre = self.genre if self.genre in GENRE_DIRECTION else ""
        return f"{NARRATION.get(lang, NARRATION['en'])} {GENRE_DIRECTION[genre]}"

    def synthesize(self, text: str, lang: str, voice: str, speed: float, quality: str) -> np.ndarray:
        text = text.strip()
        if not text:
            return silence(0)
        style = self.style(lang, voice)
        # Paragraphs read together arrive joined by single newlines: a blank line gives each its pause.
        text = re.sub(r"\n+", "\n\n", text)
        audio = self._passage(text, lang, self.voice_id(voice), style)
        return change_tempo(audio, speed) if speed != 1.0 else audio

    def _passage(self, text: str, lang: str, voice: str, style: str) -> np.ndarray:
        digest = hashlib.sha256(json.dumps([MODEL, voice, style, text], ensure_ascii=False).encode()).hexdigest()[:24]
        cached = self.dir / "cache" / f"{digest}.flac"
        if cached.is_file():
            audio, rate = sf.read(str(cached), dtype="float32")
            return resample(audio, rate)
        expected = expected_seconds(text, lang)
        best = None
        for attempt in range(3):
            audio = self._request(text, voice, style)
            seconds = len(audio) / RATE
            if best is None or abs(seconds - expected) < abs(len(best) / RATE - expected):
                best = audio
            if 0.4 * expected <= seconds <= 2.5 * expected + 2:
                break
            self.report(f"Gemini made {seconds:.0f} s for {len(text)} letters (expected about {expected:.0f} s); asking again")
        tmp = cached.with_suffix(".tmp.flac")
        sf.write(str(tmp), best, RATE, subtype="PCM_16")
        tmp.replace(cached)
        return best

    def _request(self, text: str, voice: str, style: str) -> np.ndarray:
        body = {"model": MODEL,
                "input": [{"type": "user_input", "content": [{"type": "text", "text": text,
                           "annotations": [{"type": "speech_metadata", "style": style}]}]}],
                "response_format": {"type": "audio"},
                "generation_config": {"speech_config": [{"voice": voice}]}}
        answer = self._post("/interactions", body)
        audio = [c for step in answer.get("steps", []) if step.get("type") == "model_output"
                 for c in step.get("content", []) if c.get("type") == "audio"]
        if not audio or not audio[-1].get("data"):
            raise RuntimeError("Gemini answered without audio")
        samples, rate = sf.read(io.BytesIO(base64.b64decode(audio[-1]["data"])), dtype="float32")
        if samples.ndim > 1:
            samples = samples.mean(axis=1)
        return resample(samples, rate)

    def _post(self, path: str, body: dict) -> dict:
        """POST with the waits a long book needs: rate limits are waited out, outages retried with growing
        pauses; anything else (a refused key, a bad request) fails at once."""
        outages = 0
        while True:
            try:
                response = self.http.post(API + path, headers={"x-goog-api-key": self.key}, json=body)
            except httpx.RequestError as exc:
                outages = self._outage(outages, f"no answer ({type(exc).__name__})")
                continue
            if response.status_code == 200:
                return response.json()
            if response.status_code == 429:
                quota = self._quota(response)
                self._wait(quota)
                outages = 0
                continue
            if response.status_code >= 500:
                outages = self._outage(outages, f"HTTP {response.status_code}")
                continue
            detail = _message(response)
            if response.status_code in (401, 403):
                raise RuntimeError(f"Gemini refused the API key: {detail}")
            raise RuntimeError(f"Gemini refused the request (HTTP {response.status_code}): {detail}")

    def _outage(self, outages: int, what: str) -> int:
        if outages >= len(OUTAGE_PAUSES):
            raise RuntimeError(f"Gemini is not answering ({what})")
        pause = OUTAGE_PAUSES[outages]
        self.report(f"Gemini is not answering ({what}); trying again in {pause // 60 or pause} {'min' if pause >= 60 else 's'}")
        self._idle(pause)
        return outages + 1

    def _quota(self, response: httpx.Response) -> Quota:
        detail = _message(response)
        try:
            details = response.json().get("error", {}).get("details", [])
        except ValueError:
            details = []
        daily, wait, told = False, 60.0, False
        # Google words the same limit in two ways: structured details (quotaId ...PerDay..., retryDelay "30s"), or
        # only a message: "... (limit: 10 requests per day on Free Tier). Please retry in 4h45m50s ..."
        if re.search(r"per day", detail, re.I):
            daily = True
        if m := re.search(r"retry in ((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)", detail):
            if seconds := _duration(m.group(1)):
                wait, told = seconds + 60, True
        for d in details:
            for v in d.get("violations", []):
                if "PerDay" in (v.get("quotaId") or "") or "per_day" in (v.get("quotaMetric") or "").lower():
                    daily = True
            if m := re.fullmatch(r"(\d+(?:\.\d+)?)s", d.get("retryDelay", "")):
                wait, told = float(m.group(1)) + 2, True
        # A daily limit with a short retryDelay (seconds) is only a hint; with "retry in 4h45m" Google gives the real wait.
        if daily and (not told or wait < 600):
            now = self.now().astimezone(PACIFIC)
            reset = (now + dt.timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
            wait = max(wait, (reset - now).total_seconds())
        if daily:
            wait += self.jitter() * DAILY_SPREAD_HOURS * 3600
        return Quota(wait, daily, detail)

    def _wait(self, quota: Quota) -> None:
        if self.pause_long and quota.wait > PAUSE_AFTER:
            from . import Paused

            wait = quota.wait - (self.jitter() * DAILY_SPREAD_HOURS * 3600 if quota.daily else 0)  # no spread: continue at the reset
            resume = self.now().timestamp() + max(wait, 60)
            what = "daily limit" if quota.daily else "rate limit"
            raise Paused(resume, f"Google's {what} for your Gemini key is used up; the book continues when it resets")
        if quota.daily:
            until = (self.now() + dt.timedelta(seconds=quota.wait)).astimezone()
            self.report(f"Gemini's daily limit is used up; continuing at {until:%H:%M} on {until:%d %b} "
                        "(a random time after Google's day starts again)")
        else:
            self.report(f"Gemini rate limit; waiting {quota.wait:.0f} s ({quota.detail[:160]})")
        self._idle(quota.wait)

    def _idle(self, seconds: float) -> None:
        # Also watch the wall clock: while the computer sleeps, the sleeps here do not advance, and a wait counted
        # only in steps would run hours past the time it was waiting for.
        left, deadline = seconds, time.time() + seconds
        while left > 0 and time.time() < deadline:
            self.keepalive()
            step = min(left, 60)
            self.sleep(step)
            left -= step
        self.keepalive()


def _duration(text: str) -> float:
    """Seconds in a duration such as "4h45m50s", "2m", "30.5s" (0 when there is none)."""
    parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", text or "")
    if not parts or not any(parts.groups()):
        return 0.0
    h, m, sec = parts.groups()
    return int(h or 0) * 3600 + int(m or 0) * 60 + float(sec or 0)


def _message(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("message", ""))[:300] or response.text[:300]
    except ValueError:
        return response.text[:300]


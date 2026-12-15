"""AI providers for book translation, OCR correction and modernizing Hebrew, with the user's own API keys.

Every provider is reached through the OpenAI-compatible chat API, which all of them offer: Cohere's compatibility
endpoint, Google AI Studio, NVIDIA's API catalog, Mistral, OpenRouter, and a local Ollama or llama.cpp server.
In the local app the API keys and model choices are kept in ``<data dir>/ai-providers.json`` on this computer; on the
public site each signed-in user's keys are kept encrypted in the database (web/keys.py). Either way a key is only
sent to the provider it belongs to, and never returned by the app's API.

Usage limits: a short rate limit is waited out. A limit that lasts (a free tier's daily or monthly quota) ends the
run with ProviderUnavailable(kind="quota", resume_at=...): when the provider says when it resets, that time,
otherwise the provider's usual reset (``reset`` in the catalogue). The job then waits until then (web/jobs.py).

A job is given a list of providers in order: when one refuses (its rate limit or monthly quota is used up, or it
keeps failing) the job carries on with the next one, so a free quota running out never stops a book.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

TASKS = ("translate", "ocrfix", "modernize")

# The catalogue. "models" is the default model per task (a provider without a model for a task is not offered for
# it); the user may change the model in the settings. Limits are what the providers state for their free tiers and
# can change; "min_interval" spaces requests to stay under the per-minute limit; "parallel" is how many requests a
# job may have in flight at once (tasks without running context only); "extra_tokens" is added to every answer's
# token budget for models that think before they answer; "timeout" is how long one answer may take (seconds).
CATALOGUE: list[dict[str, Any]] = [
    {
        "id": "cohere", "label": "Cohere", "base_url": "https://api.cohere.ai/compatibility/v1",
        "models": {"translate": "north-small-translate-1.0", "ocrfix": "command-a-03-2025",
                   "modernize": "command-a-03-2025"},
        "key_url": "https://dashboard.cohere.com/api-keys",
        "about": "North Small Translate: the best Hebrew translation in our tests. Free trial key: 1,000 requests a "
                 "month, 40 a minute, for personal use.",
        "min_interval": 1.6, "parallel": 2,
        "reset": "month", "free": "Free trial key: 1,000 requests a month, 40 a minute (personal use).",
        "steps": ["Sign up at cohere.com (free)", "Open API keys and copy the trial key", "Paste it here"],
    },
    {
        "id": "google", "label": "Google AI Studio", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "models": {"translate": "gemma-4-31b-it", "ocrfix": "gemma-4-31b-it", "modernize": "gemma-4-31b-it"},
        "key_url": "https://aistudio.google.com/apikey",
        "about": "Gemma 4 31B, strong in Hebrew. Free key; the daily limit is shown in AI Studio. Free-tier requests "
                 "may be used by Google to improve its products.",
        "min_interval": 4.5,
        "reset": "pacific-day", "free": "Free key: a daily number of requests (shown in AI Studio); also makes audiobooks.",
        "steps": ["Sign in with your Google account", "Press Create API key", "Copy the key and paste it here"],
    },
    {
        "id": "nvidia", "label": "NVIDIA", "base_url": "https://integrate.api.nvidia.com/v1",
        "models": {"translate": "nvidia/nemotron-3-ultra-550b-a55b", "ocrfix": "nvidia/nemotron-3-ultra-550b-a55b",
                   "modernize": "nvidia/nemotron-3-ultra-550b-a55b"},
        "key_url": "https://build.nvidia.com/settings/api-keys",
        "about": "Nemotron 3 Ultra (550B) on NVIDIA's free API catalog: the best at modernizing Hebrew and repairing "
                 "scanned text in our tests. About 40 requests a minute, no monthly quota; trial terms (NVIDIA "
                 "records requests). Other models to try here: moonshotai/kimi-k3.1-pro, z-ai/glm-5.3-flash.",
        "min_interval": 1.6, "parallel": 8, "extra_tokens": 20000,
        "reset": "minute", "free": "Free API catalog: about 40 requests a minute, no monthly quota.",
        "steps": ["Sign in or create a free NVIDIA developer account", "Press Generate API key", "Copy the key (it starts with nvapi-) and paste it here"],
    },
    {
        "id": "mistral", "label": "Mistral", "base_url": "https://api.mistral.ai/v1",
        "models": {"translate": "mistral-large-latest", "ocrfix": "mistral-large-latest",
                   "modernize": "mistral-large-latest"},
        "key_url": "https://console.mistral.ai/api-keys",
        "about": "Mistral Large (ranked near the top for Hebrew). Free mode with low limits; free requests may be used "
                 "for training.",
        "min_interval": 1.2,
        "reset": "month", "free": "Free Experiment plan: low limits, requests may be used for training.",
        "steps": ["Sign in to the Mistral console", "Choose the free Experiment plan (a phone number is asked)", "Create an API key and paste it here"],
    },
    {
        "id": "openrouter", "label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
        "models": {"translate": "google/gemma-4-31b-it:free", "ocrfix": "google/gemma-4-31b-it:free",
                   "modernize": "nvidia/nemotron-3-ultra-550b-a55b:free"},
        "key_url": "https://openrouter.ai/keys",
        "about": "Free models (\":free\"): 20 requests a minute, 50 a day (1,000 after buying $10 of credit).",
        "min_interval": 3.2, "extra_tokens": 12000,
        "reset": "utc-day", "free": "Free models: 20 requests a minute, 50 a day (1,000 a day after buying $10 of credit).",
        "steps": ["Sign in at openrouter.ai", "Press Create API key", "Copy the key and paste it here"],
    },
    {
        "id": "local", "label": "This computer (Ollama)", "base_url": "http://127.0.0.1:11434/v1",
        "models": {"translate": "translategemma:27b", "ocrfix": "hf.co/dicta-il/DictaLM-3.0-Nemotron-12B-Instruct-GGUF:Q6_K",
                   "modernize": "hf.co/dicta-il/DictaLM-3.0-Nemotron-12B-Instruct-GGUF:Q6_K"},
        "key_url": "https://ollama.com/download", "needs_key": False, "timeout": 3600,
        "about": "Runs on this computer with Ollama: no limits and nothing leaves the computer, but slow (a novel "
                 "takes many hours) and the computer is busy meanwhile.",
        "min_interval": 0.0, "local_only": True,
    },
]
BY_ID = {p["id"]: p for p in CATALOGUE}
SERVER_PROVIDERS = [p["id"] for p in CATALOGUE if not p.get("local_only")]  # the public site never reaches localhost
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,120}$")
PACIFIC = ZoneInfo("America/Los_Angeles")
SHORT_WAIT = 120.0  # a rate limit that clears within this is waited out; a longer one stops the run


class ProviderUnavailable(Exception):
    """The provider cannot take more requests now. kind: "quota" (a usage limit; resume_at is when it is expected to
    reset), "key" (the key was refused), "outage" (not answering) or "other"."""

    def __init__(self, message: str, kind: str = "other", resume_at: float | None = None, label: str = ""):
        super().__init__(message)
        self.kind, self.resume_at, self.label = kind, resume_at, label


def next_reset(provider_id: str, now: float | None = None, scope: str = "") -> float:
    """When a provider's usage limit is expected to reset, from its usual rules (a few minutes after, to be safe):
    Google's day runs midnight to midnight Pacific time, OpenRouter's in UTC, Cohere's trial and Mistral's free plan
    count by the month."""
    now = time.time() if now is None else now
    scope = scope or BY_ID.get(provider_id, {}).get("reset", "")
    utc = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    if scope == "pacific-day":
        local = utc.astimezone(PACIFIC)
        reset = (local + dt.timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        return reset.timestamp()
    if scope == "utc-day":
        return (utc + dt.timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0).timestamp()
    if scope == "month":
        first = (utc.replace(day=1) + dt.timedelta(days=32)).replace(day=1, hour=0, minute=5, second=0, microsecond=0)
        return first.timestamp()
    if scope == "minute":
        return now + 300
    return now + 3600


def _duration(text: str) -> float | None:
    """Seconds in "4h45m50s", "1m30s", "30s", "90" or "1.5"."""
    text = (text or "").strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:(\d+(?:\.\d+)?)s)?", text)
    if not m or not any(m.groups()):
        return None
    h, mi, se = m.groups()
    return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)


def limit_wait(headers: Any, detail: str, now: float | None = None) -> tuple[float | None, str]:
    """What a 429 answer says: (seconds until the limit resets, if it says; scope "day", "month" or "")."""
    now = time.time() if now is None else now
    wait: float | None = None
    for name in ("retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset", "x-ratelimit-reset-tokens"):
        value = (headers.get(name) if headers is not None else None) or ""
        if not value:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", value.strip()):
            n = float(value)
            seconds = n / 1000 - now if n > 1e12 else n - now if n > 1e9 else n  # epoch ms, epoch s, or seconds
        else:
            seconds = _duration(value)
        if seconds is not None and seconds >= 0:
            wait = max(wait or 0.0, seconds)
    if m := re.search(r"retry in ((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)", detail):
        wait = max(wait or 0.0, _duration(m.group(1)) or 0.0)
    if m := re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', detail):
        wait = max(wait or 0.0, float(m.group(1)))
    scope = ""
    if re.search(r"per[ _-]?day|PerDay|daily|requests per day|RPD", detail, re.I):
        scope = "day"
    elif re.search(r"month", detail, re.I):
        scope = "month"
    return wait, scope


class KeyStore:
    """Where API keys and model choices live. Subclasses read and write {provider: {"key", "models"}}."""

    providers: list[str] = [p["id"] for p in CATALOGUE]

    def load(self) -> dict[str, dict[str, Any]]:
        raise NotImplementedError

    def stored(self) -> dict[str, dict[str, Any]]:
        """What public() describes; a store may leave the keys encrypted here."""
        return self.load()

    def public(self) -> list[dict[str, Any]]:
        """The catalogue for the app, with what is configured (never the keys themselves)."""
        stored = self.stored()
        out = []
        for p in CATALOGUE:
            if p["id"] not in self.providers:
                continue
            s = stored.get(p["id"], {})
            key = s.get("key", "")
            hint = s.get("hint") or (f"…{key[-4:]}" if len(key) > 8 else "")
            out.append({
                "id": p["id"], "label": p["label"], "about": p["about"], "key_url": p["key_url"],
                "free": p.get("free", ""), "steps": p.get("steps", []),
                "needs_key": p.get("needs_key", True), "has_key": bool(key or s.get("hint")),
                "key_hint": hint,
                "models": {t: (s.get("models", {}).get(t) or p["models"].get(t, "")) for t in TASKS},
                "default_models": p["models"],
                "ready": bool(key or s.get("hint")) or not p.get("needs_key", True),
            })
        return out

    @staticmethod
    def clean_models(pid: str, models: dict[str, Any]) -> dict[str, str]:
        """The model choices worth keeping: valid names that are not the provider's default."""
        out = {}
        for task, model in (models or {}).items():
            model = (model or "").strip() if isinstance(model, str) else ""
            if task in TASKS and model and model != BY_ID[pid]["models"].get(task):
                if not MODEL_RE.match(model):
                    raise ValueError(f"{BY_ID[pid]['label']}: that is not a model name")
                out[task] = model
        return out

    def client(self, provider_id: str, task: str) -> "ChatClient":
        if provider_id not in self.providers:
            raise ProviderUnavailable(f"{provider_id} is not available here")
        p = BY_ID[provider_id]
        s = self.load().get(provider_id, {})
        model = s.get("models", {}).get(task) or p["models"].get(task)
        if not model:
            raise ProviderUnavailable(f"{p['label']} has no model for this task")
        key = s.get("key", "")
        if p.get("needs_key", True) and not key:
            raise ProviderUnavailable(f"{p['label']}: no API key saved", kind="key", label=p["label"])
        return ChatClient(provider_id, p["label"], p["base_url"], model, key, p.get("min_interval", 0.0),
                          parallel=p.get("parallel", 1), extra_tokens=p.get("extra_tokens", 0),
                          timeout=p.get("timeout", 300))


class AiSettings(KeyStore):
    """API keys and model choices, in the data folder of this computer (the local app)."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "ai-providers.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data.get("providers", {}) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, updates: dict[str, dict[str, Any]]) -> None:
        """Merge updates: {"cohere": {"key": "...", "models": {"translate": "..."}}}; an empty key removes it."""
        with self._lock:
            current = self.load()
            for pid, values in updates.items():
                if pid not in BY_ID:
                    continue
                entry = current.setdefault(pid, {})
                if "key" in values:
                    key = (values.get("key") or "").strip()
                    if key:
                        entry["key"] = key
                    else:
                        entry.pop("key", None)
                if "models" in values:
                    models = {**entry.get("models", {})}
                    for task in TASKS:
                        if task in (values.get("models") or {}):
                            models.pop(task, None)
                    models.update(self.clean_models(pid, values.get("models") or {}))
                    entry["models"] = models
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"providers": current}, indent=1), encoding="utf-8")


class StaticKeys(KeyStore):
    """Keys handed over for one job (the public site's AI worker gets its owner's keys with the job)."""

    providers = SERVER_PROVIDERS

    def __init__(self, keys: dict[str, dict[str, Any]]):
        self._keys = {pid: v for pid, v in keys.items() if pid in BY_ID}

    def load(self) -> dict[str, dict[str, Any]]:
        return self._keys

    def client(self, provider_id: str, task: str) -> "ChatClient":
        p = BY_ID[provider_id]
        s = self.load().get(provider_id, {})
        model = s.get("models", {}).get(task) or p["models"].get(task)
        if not model:
            raise ProviderUnavailable(f"{p['label']} has no model for this task")
        key = s.get("key", "")
        if p.get("needs_key", True) and not key:
            raise ProviderUnavailable(f"{p['label']}: no API key saved")
        return ChatClient(provider_id, p["label"], p["base_url"], model, key, p.get("min_interval", 0.0),
                          parallel=p.get("parallel", 1), extra_tokens=p.get("extra_tokens", 0),
                          timeout=p.get("timeout", 300))


@dataclass
class ChatClient:
    provider_id: str
    label: str
    base_url: str
    model: str
    key: str = ""
    min_interval: float = 0.0
    parallel: int = 1
    extra_tokens: int = 0
    timeout: float = 300
    requests: int = 0
    _last: float = field(default=0.0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def _wait_turn(self) -> None:
        """Space the requests (from all threads) min_interval apart."""
        with self._lock:
            now = time.monotonic()
            start = max(now, self._last + self.min_interval)
            self._last = start
        if start > now:
            time.sleep(start - now)

    def chat(self, system: str, user: str, max_tokens: int = 4096, temperature: float = 0.3, quick: bool = False) -> str:
        """One chat completion. Waits through short rate limits; raises ProviderUnavailable when the provider
        will not answer (quota used up, persistent rate limit, bad key, unreachable). quick: one try, no waiting
        (testing a key)."""
        body = {"model": self.model, "temperature": temperature, "max_tokens": max_tokens + self.extra_tokens,
                "stream": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        waits = outages = 0
        for attempt in range(12):
            self._wait_turn()
            req = urllib.request.Request(self.base_url.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                         headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.loads(r.read())
                with self._lock:
                    self.requests += 1
                text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
            except urllib.error.HTTPError as e:
                detail = e.read()[:1500].decode("utf-8", "replace")
                if e.code in (401, 403):
                    raise ProviderUnavailable(f"{self.label} refused the API key ({e.code}). Check the key in AI keys.",
                                              kind="key", label=self.label) from None
                if e.code == 402:
                    raise ProviderUnavailable(f"{self.label}: the account has no credit left ({_short(detail)})",
                                              kind="quota", resume_at=next_reset(self.provider_id), label=self.label) from None
                if e.code == 429:
                    wait, scope = limit_wait(e.headers, detail)
                    lasting = scope or (wait is not None and wait > SHORT_WAIT) or (
                        re.search(r"quota|exceed|limit reached|insufficient|credits", detail, re.I) and waits >= 1)
                    if lasting:
                        resume = time.time() + wait if wait and wait > SHORT_WAIT else next_reset(
                            self.provider_id, scope="pacific-day" if scope == "day" and self.provider_id == "google"
                            else "utc-day" if scope == "day" else scope)
                        raise ProviderUnavailable(f"{self.label}: usage limit reached ({_short(detail)})", kind="quota",
                                                  resume_at=resume, label=self.label) from None
                    if quick:
                        raise ProviderUnavailable(f"{self.label}: busy right now (rate limit); try again in a minute",
                                                  kind="quota", resume_at=time.time() + (wait or 60), label=self.label) from None
                    wait = min(SHORT_WAIT, wait) if wait is not None else min(SHORT_WAIT, 20.0 * (attempt + 1))
                    waits += 1
                    log.info("%s is rate limiting; waiting %.0f s", self.label, wait)
                    time.sleep(wait)
                    continue
                if e.code >= 500:
                    if quick:
                        raise ProviderUnavailable(f"{self.label}: not answering (server error {e.code})", kind="outage", label=self.label) from None
                    outages = self._outage(outages, f"server error {e.code}")
                    continue
                raise ProviderUnavailable(f"{self.label}: request rejected ({e.code}: {_short(detail)})", label=self.label) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
                if quick:
                    raise ProviderUnavailable(f"{self.label}: not answering ({e})", kind="outage", label=self.label) from None
                outages = self._outage(outages, f"no answer ({e})")
        raise ProviderUnavailable(f"{self.label}: kept refusing requests (rate limit)", kind="quota",
                                  resume_at=time.time() + 3600, label=self.label)

    OUTAGE_PAUSES = (30, 60, 120, 240, 300, 300)  # about 17 minutes of pauses before giving up on the provider

    def _outage(self, outages: int, what: str) -> int:
        """A provider that is overloaded or down for a while (timeouts, 5xx): pause longer each time, and give up
        (ProviderUnavailable) only after OUTAGE_PAUSES are used, so a passing outage does not stop the book."""
        if outages >= len(self.OUTAGE_PAUSES):
            raise ProviderUnavailable(f"{self.label}: not answering ({what})", kind="outage",
                                      resume_at=time.time() + 3600, label=self.label)
        pause = self.OUTAGE_PAUSES[outages]
        log.warning("%s: %s; trying again in %d s", self.label, what, pause)
        time.sleep(pause)
        return outages + 1


class ProviderChain:
    """Providers in the order the user chose; moves on to the next when one becomes unavailable. When the last one
    gives up too, the error says when to try again: the earliest time one of them is expected to take requests."""

    def __init__(self, settings: KeyStore, provider_ids: list[str], task: str):
        self.clients: list[ChatClient] = []
        self.skipped: list[str] = []
        self.failures: list[ProviderUnavailable] = []
        for pid in provider_ids:
            if pid not in BY_ID:
                continue
            try:
                self.clients.append(settings.client(pid, task))
            except ProviderUnavailable as exc:
                self.skipped.append(str(exc))
        if not self.clients:
            raise ProviderUnavailable("No usable AI provider: " + "; ".join(self.skipped or ["none chosen"]), kind="key")
        self.index = 0
        self._lock = threading.Lock()

    def exhausted(self) -> ProviderUnavailable:
        """One error for all the providers that gave up."""
        waiting = [f for f in self.failures if f.kind in ("quota", "outage") and f.resume_at]
        if waiting:
            first = min(waiting, key=lambda f: f.resume_at or 0)
            names = ", ".join(dict.fromkeys(f.label for f in waiting if f.label)) or "The AI provider"
            return ProviderUnavailable(f"{names}: usage limit reached", kind="quota", resume_at=first.resume_at,
                                       label=first.label)
        last = self.failures[-1] if self.failures else ProviderUnavailable("No AI provider answered")
        return last

    @property
    def current(self) -> ChatClient:
        return self.clients[self.index]

    @property
    def parallel(self) -> int:
        """How many requests the current provider may have in flight at once."""
        return max(1, self.current.parallel)

    def chat(self, system: str, user: str, max_tokens: int = 4096) -> tuple[str, ChatClient]:
        while True:
            index = self.index
            client = self.clients[index]
            try:
                return client.chat(system, user, max_tokens=max_tokens), client
            except ProviderUnavailable as exc:
                with self._lock:
                    if self.index == index:  # several threads may see the same provider fail: move on once
                        log.warning("%s", exc)
                        self.failures.append(exc)
                        if index + 1 >= len(self.clients):
                            raise self.exhausted() from None
                        self.index = index + 1
                        log.warning("Continuing with %s (%s)", self.current.label, self.current.model)

    def usage(self) -> dict[str, int]:
        return {c.label: c.requests for c in self.clients if c.requests}


def _short(detail: str) -> str:
    """A provider's error, short and on one line, for the job's log and the user."""
    try:
        data = json.loads(detail)
        err = data[0] if isinstance(data, list) and data else data
        err = err.get("error", err) if isinstance(err, dict) else err
        message = err.get("message", "") if isinstance(err, dict) else str(err)
        detail = message or detail
    except ValueError:
        pass
    return " ".join(detail.split())[:200]

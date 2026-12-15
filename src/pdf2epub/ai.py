"""AI providers for book translation, OCR correction and modernizing Hebrew (local app only).

Every provider is reached through the OpenAI-compatible chat API, which all of them offer: Cohere's compatibility
endpoint, Google AI Studio, NVIDIA's API catalog, Mistral, OpenRouter, and a local Ollama or llama.cpp server.
The user's API keys and model choices are kept in ``<data dir>/ai-providers.json`` on this computer only; they are
never sent anywhere except to the provider they belong to, and never returned by the app's API.

A job is given a list of providers in order: when one refuses (its rate limit or monthly quota is used up, or it
keeps failing) the job carries on with the next one, so a free quota running out never stops a book.
"""

from __future__ import annotations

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
    },
    {
        "id": "google", "label": "Google AI Studio", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "models": {"translate": "gemma-4-31b-it", "ocrfix": "gemma-4-31b-it", "modernize": "gemma-4-31b-it"},
        "key_url": "https://aistudio.google.com/apikey",
        "about": "Gemma 4 31B, strong in Hebrew. Free key; the daily limit is shown in AI Studio. Free-tier requests "
                 "may be used by Google to improve its products.",
        "min_interval": 4.5,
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
    },
    {
        "id": "mistral", "label": "Mistral", "base_url": "https://api.mistral.ai/v1",
        "models": {"translate": "mistral-large-latest", "ocrfix": "mistral-large-latest",
                   "modernize": "mistral-large-latest"},
        "key_url": "https://console.mistral.ai/api-keys",
        "about": "Mistral Large (ranked near the top for Hebrew). Free mode with low limits; free requests may be used "
                 "for training.",
        "min_interval": 1.2,
    },
    {
        "id": "openrouter", "label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
        "models": {"translate": "google/gemma-4-31b-it:free", "ocrfix": "google/gemma-4-31b-it:free",
                   "modernize": "nvidia/nemotron-3-ultra-550b-a55b:free"},
        "key_url": "https://openrouter.ai/keys",
        "about": "Free models (\":free\"): 20 requests a minute, 50 a day (1,000 after buying $10 of credit).",
        "min_interval": 3.2, "extra_tokens": 12000,
    },
    {
        "id": "local", "label": "This computer (Ollama)", "base_url": "http://127.0.0.1:11434/v1",
        "models": {"translate": "translategemma:27b", "ocrfix": "hf.co/dicta-il/DictaLM-3.0-Nemotron-12B-Instruct-GGUF:Q6_K",
                   "modernize": "hf.co/dicta-il/DictaLM-3.0-Nemotron-12B-Instruct-GGUF:Q6_K"},
        "key_url": "https://ollama.com/download", "needs_key": False, "timeout": 3600,
        "about": "Runs on this computer with Ollama: no limits and nothing leaves the computer, but slow (a novel "
                 "takes many hours) and the computer is busy meanwhile.",
        "min_interval": 0.0,
    },
]
BY_ID = {p["id"]: p for p in CATALOGUE}


class ProviderUnavailable(Exception):
    """The provider cannot take more requests now (quota, rate limit that does not clear, bad key, offline)."""


class AiSettings:
    """API keys and model choices, in the data folder of this computer."""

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
                for task, model in (values.get("models") or {}).items():
                    if task in TASKS:
                        model = (model or "").strip()
                        if model and model != BY_ID[pid]["models"].get(task):  # a default is not pinned
                            entry.setdefault("models", {})[task] = model
                        else:
                            entry.get("models", {}).pop(task, None)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"providers": current}, indent=1), encoding="utf-8")

    def public(self) -> list[dict[str, Any]]:
        """The catalogue for the app, with what is configured (never the keys themselves)."""
        stored = self.load()
        out = []
        for p in CATALOGUE:
            s = stored.get(p["id"], {})
            key = s.get("key", "")
            out.append({
                "id": p["id"], "label": p["label"], "about": p["about"], "key_url": p["key_url"],
                "needs_key": p.get("needs_key", True), "has_key": bool(key),
                "key_hint": f"…{key[-4:]}" if len(key) > 8 else "",
                "models": {t: (s.get("models", {}).get(t) or p["models"].get(t, "")) for t in TASKS},
                "default_models": p["models"],
                "ready": bool(key) or not p.get("needs_key", True),
            })
        return out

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

    def chat(self, system: str, user: str, max_tokens: int = 4096, temperature: float = 0.3) -> str:
        """One chat completion. Waits through short rate limits; raises ProviderUnavailable when the provider
        will not answer (quota used up, persistent rate limit, bad key, unreachable)."""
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
                detail = e.read()[:300].decode("utf-8", "replace")
                if e.code in (401, 403):
                    raise ProviderUnavailable(f"{self.label}: the API key was refused ({e.code})") from None
                if e.code == 429:
                    if re.search(r"month|quota|exceed|limit reached|insufficient", detail, re.I) and waits >= 1:
                        raise ProviderUnavailable(f"{self.label}: quota used up ({detail[:120]})") from None
                    retry = e.headers.get("retry-after")
                    wait = min(90.0, float(retry)) if retry and retry.replace(".", "").isdigit() else 20.0 * (attempt + 1)
                    waits += 1
                    log.info("%s is rate limiting; waiting %.0f s", self.label, wait)
                    time.sleep(wait)
                    continue
                if e.code >= 500:
                    outages = self._outage(outages, f"server error {e.code}")
                    continue
                raise ProviderUnavailable(f"{self.label}: request rejected ({e.code}: {detail[:160]})") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
                outages = self._outage(outages, f"no answer ({e})")
        raise ProviderUnavailable(f"{self.label}: kept refusing requests")

    OUTAGE_PAUSES = (30, 60, 120, 240, 300, 300)  # about 17 minutes of pauses before giving up on the provider

    def _outage(self, outages: int, what: str) -> int:
        """A provider that is overloaded or down for a while (timeouts, 5xx): pause longer each time, and give up
        (ProviderUnavailable) only after OUTAGE_PAUSES are used, so a passing outage does not stop the book."""
        if outages >= len(self.OUTAGE_PAUSES):
            raise ProviderUnavailable(f"{self.label}: not answering ({what})")
        pause = self.OUTAGE_PAUSES[outages]
        log.warning("%s: %s; trying again in %d s", self.label, what, pause)
        time.sleep(pause)
        return outages + 1


class ProviderChain:
    """Providers in the order the user chose; moves on to the next when one becomes unavailable."""

    def __init__(self, settings: AiSettings, provider_ids: list[str], task: str):
        self.clients: list[ChatClient] = []
        self.skipped: list[str] = []
        for pid in provider_ids:
            if pid not in BY_ID:
                continue
            try:
                self.clients.append(settings.client(pid, task))
            except ProviderUnavailable as exc:
                self.skipped.append(str(exc))
        if not self.clients:
            raise ProviderUnavailable("No usable AI provider: " + "; ".join(self.skipped or ["none chosen"]))
        self.index = 0
        self._lock = threading.Lock()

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
                        if index + 1 >= len(self.clients):
                            raise
                        self.index = index + 1
                        log.warning("Continuing with %s (%s)", self.current.label, self.current.model)

    def usage(self) -> dict[str, int]:
        return {c.label: c.requests for c in self.clients if c.requests}

"""The public site's AI book tools and online voices with each user's own API key: keeping the keys, the AI worker
API, usage limits that pause a job until they reset, and continuing it then."""

import dataclasses
import datetime as dt
import io
import json
import shutil
import sys
import time
import urllib.error
from email.message import Message
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_bookai import _epub
from test_server_mode import BASE, Site, make_epub

from pdf2epub import ai
from pdf2epub.web import aiworker
from pdf2epub.web.keys import KeyCipher
from pdf2epub.web.server import create_app
from pdf2epub.web.worker import run_action

AI_TOKEN = "a" * 40
VOICE_TOKEN = "v" * 40
SECRET = "k" * 48
GOOGLE_KEY = "AIzaSy-owners-own-key-0001"


def _site(tmp_path: Path, **kw) -> Site:
    site = Site(tmp_path)
    settings = dataclasses.replace(site.settings, key_secret=SECRET, ai_token=AI_TOKEN, voice_token=VOICE_TOKEN, **kw)
    site.settings = settings
    site.app = create_app(settings=settings, start_worker=False)
    site.db = site.app.state.db
    return site


def _done_book(site: Site, c: TestClient, language: str = "en", data: bytes | None = None) -> str:
    job = site.upload(c, "book.epub", make_epub(), "application/epub+zip").json()
    path = site.app.state.library.dir(job["id"])
    (path / "book.epub").write_bytes(data or _epub(["Hello world.", "Second paragraph here."], language))
    site.db.update_job(job["id"], status="done", pending=None, language=language, title="A Book")
    return job["id"]


def _worker(site: Site, token: str = AI_TOKEN) -> TestClient:
    return TestClient(site.app, base_url=BASE, headers={"Authorization": f"Bearer {token}", "X-AI-Worker": "box"})


# -- keeping the keys ---------------------------------------------------------------------------------------


def test_cipher_binds_the_key_to_its_owner_and_provider():
    cipher = KeyCipher(SECRET)
    sealed = cipher.encrypt("u1", "google", GOOGLE_KEY)
    assert GOOGLE_KEY not in sealed and cipher.decrypt("u1", "google", sealed) == GOOGLE_KEY
    with pytest.raises(Exception):
        cipher.decrypt("u2", "google", sealed)  # copied to another user's row: useless
    with pytest.raises(Exception):
        KeyCipher("x" * 48).decrypt("u1", "google", sealed)


def test_keys_are_saved_encrypted_and_never_sent_back(tmp_path: Path):
    site = _site(tmp_path)
    user = site.client("reader@example.com")
    assert user.get("/api/me").json()["ai"] is True
    listed = user.get("/api/ai/providers").json()["providers"]
    assert "local" not in {p["id"] for p in listed}  # the public site never offers this computer's Ollama
    google = next(p for p in listed if p["id"] == "google")
    assert google["key_url"].startswith("https://aistudio.google.com") and google["steps"] and not google["has_key"]

    res = user.post("/api/ai/providers", json={"google": {"key": GOOGLE_KEY}})
    assert res.status_code == 200 and GOOGLE_KEY not in res.text
    google = next(p for p in res.json()["providers"] if p["id"] == "google")
    assert google["has_key"] and google["key_hint"] == "…0001" and google["ready"]
    assert GOOGLE_KEY not in user.get("/api/ai/providers").text
    rows = site.db.user_keys(user.user["id"])
    assert len(rows) == 1 and GOOGLE_KEY not in json.dumps(rows) and rows[0]["secret"].startswith("v1:")
    # Nothing in the audit log or the database file holds the key itself.
    assert GOOGLE_KEY.encode() not in (tmp_path / "pdf2epub.db").read_bytes()

    assert user.post("/api/ai/providers", json={"google": {"key": "has spaces in it"}}).status_code == 400
    assert user.post("/api/ai/providers", json={"google": {"models": {"translate": "bad model name!"}}}).status_code == 400
    # Another user sees none of it.
    other = site.client("other@example.com")
    assert not next(p for p in other.get("/api/ai/providers").json()["providers"] if p["id"] == "google")["has_key"]

    res = user.delete("/api/ai/providers/google/key")
    assert res.status_code == 200 and site.db.user_keys(user.user["id"]) == []


def test_openrouter_one_click_connect_keeps_the_key_on_the_server(tmp_path: Path, monkeypatch):
    import httpx

    site = _site(tmp_path)
    user = site.client("reader@example.com")
    sent = {}
    OR_KEY = "sk-or-v1-users-own-key-0042"

    def fake_post(url, json=None, timeout=None):
        sent.update(url=url, body=json)
        ok = json["code"] == "good-code-123"
        return httpx.Response(200 if ok else 403, json={"key": OR_KEY} if ok else {"error": "Invalid code"},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    verifier = "v" * 64
    res = user.post("/api/ai/openrouter/connect", json={"code": "good-code-123", "code_verifier": verifier})
    assert res.status_code == 200 and OR_KEY not in res.text
    assert sent["url"] == "https://openrouter.ai/api/v1/auth/keys"
    assert sent["body"] == {"code": "good-code-123", "code_verifier": verifier, "code_challenge_method": "S256"}
    router = next(p for p in res.json()["providers"] if p["id"] == "openrouter")
    assert router["has_key"] and router["key_hint"] == "…0042"
    assert OR_KEY.encode() not in (tmp_path / "pdf2epub.db").read_bytes()

    bad = user.post("/api/ai/openrouter/connect", json={"code": "expired-code-1", "code_verifier": verifier})
    assert bad.status_code == 400
    assert user.post("/api/ai/openrouter/connect", json={"code": "x y", "code_verifier": "short"}).status_code == 400
    guest = TestClient(site.app, base_url=BASE, headers={"Origin": BASE})
    assert guest.post("/api/ai/openrouter/connect", json={"code": "good-code-123", "code_verifier": verifier}).status_code in (401, 403, 404)


def test_guests_and_a_site_without_the_key_secret_get_no_ai_tools(tmp_path: Path):
    site = _site(tmp_path)
    guest = TestClient(site.app, base_url=BASE, headers={"Origin": BASE})
    assert guest.get("/api/ai/providers").status_code in (401, 404)
    plain = Site(tmp_path / "plain")  # no PDF2EPUB_KEY_SECRET
    user = plain.client("reader@example.com")
    assert user.get("/api/me").json()["ai"] is False
    assert user.get("/api/ai/providers").status_code == 404
    assert _worker(plain).post("/api/ai-worker/claim").status_code == 404


# -- running a job ------------------------------------------------------------------------------------------


def test_ai_job_runs_on_the_ai_worker_with_only_its_owners_keys(tmp_path: Path):
    site = _site(tmp_path)
    owner, other = site.client("reader@example.com"), site.client("other@example.com")
    other.post("/api/ai/providers", json={"google": {"key": "AIzaSy-someone-elses-key"}})
    book = _done_book(site, owner)
    res = owner.post(f"/api/jobs/{book}/translate", json={"providers": ["google", "cohere"], "notes": ""})
    assert res.status_code == 400 and "key" in res.json()["detail"]  # no key yet
    owner.post("/api/ai/providers", json={"google": {"key": GOOGLE_KEY}})
    res = owner.post(f"/api/jobs/{book}/translate", json={"providers": ["google", "cohere", "local"], "notes": ""})
    assert res.status_code == 200, res.text
    job = res.json()
    assert job["options"]["providers"] == ["google"] and job["options"]["auto_resume"] is True  # only keys the user has

    assert _worker(site, token="b" * 40).post("/api/ai-worker/claim").status_code == 401
    w = _worker(site)
    claim = w.post("/api/ai-worker/claim").json()
    assert claim["id"] == job["id"] and claim["task"] == "translate"
    assert claim["keys"] == {"google": {"key": GOOGLE_KEY, "models": {}}}  # this owner's key, nothing else
    assert w.post("/api/ai-worker/claim").status_code == 204
    assert w.get(f"/api/ai-worker/jobs/{job['id']}/input").content[:2] == b"PK"
    assert w.get(f"/api/ai-worker/jobs/{job['id']}/cache").status_code == 204
    assert w.put(f"/api/ai-worker/jobs/{job['id']}/cache", content=b'{"x": 1}').status_code == 200
    assert w.post(f"/api/ai-worker/jobs/{job['id']}/progress", json={"done": 1, "total": 2, "log": ["Using Google"]}).status_code == 200
    # Another worker name cannot act on it.
    stranger = TestClient(site.app, base_url=BASE, headers={"Authorization": f"Bearer {AI_TOKEN}", "X-AI-Worker": "other"})
    assert stranger.post(f"/api/ai-worker/jobs/{job['id']}/progress", json={"done": 2, "total": 2}).status_code == 409

    translated = _epub(["שלום עולם.", "פסקה שנייה כאן."], "he")
    assert w.put(f"/api/ai-worker/jobs/{job['id']}/output", content=translated).status_code == 200
    res = w.post(f"/api/ai-worker/jobs/{job['id']}/finish", json={"ai": {"changed": 2, "paragraphs": 2, "flagged": [], "providers": {"Google AI Studio": 1}, "evil": "<script>"}, "seconds": 3})
    assert res.status_code == 200
    row = site.db.job(job["id"])
    assert row["pending"] == "finalize" and row["status"] == "queued" and "evil" not in row["report"]["ai"]
    # The sandboxed conversion worker checks the new book; then it can be downloaded.
    claimed = site.db.claim_job("sandbox")
    assert claimed and claimed["id"] == job["id"]
    run_action(site.settings, site.db, site.app.state.library, job["id"])
    done = owner.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "done" and done["report"]["ai"]["changed"] == 2 and done["language"] == "he", done
    assert owner.get(f"/api/jobs/{job['id']}/epub").content == translated


def test_a_usage_limit_pauses_the_job_until_it_resets(tmp_path: Path):
    site = _site(tmp_path)
    owner = site.client("reader@example.com")
    owner.post("/api/ai/providers", json={"google": {"key": GOOGLE_KEY}})
    book = _done_book(site, owner)
    job = owner.post(f"/api/jobs/{book}/translate", json={"providers": ["google"]}).json()
    w = _worker(site)
    w.post("/api/ai-worker/claim")
    reset = time.time() + 5 * 3600
    res = w.post(f"/api/ai-worker/jobs/{job['id']}/pause", json={"resume_at": reset, "message": "Google AI Studio: usage limit reached"})
    assert res.status_code == 200 and res.json()["outcome"] == "scheduled", res.text
    waiting = owner.get(f"/api/jobs/{job['id']}").json()
    assert waiting["status"] == "queued" and waiting["resume_at"] == pytest.approx(reset) and "usage limit" in waiting["notice"]
    assert w.post("/api/ai-worker/claim").status_code == 204  # not before the reset

    # The user stops it: it can be continued by hand, or set to continue at the reset again.
    held = owner.post(f"/api/jobs/{job['id']}/hold").json()
    assert held["status"] == "failed" and held["resume_at"] == pytest.approx(reset) and "usage limit" in held["error"]
    again = owner.post(f"/api/jobs/{job['id']}/resume", json={"when": "reset"}).json()
    assert again["status"] == "queued" and again["resume_at"] == pytest.approx(reset)
    now = owner.post(f"/api/jobs/{job['id']}/resume", json={"when": "now"}).json()
    assert now["resume_at"] is None and w.post("/api/ai-worker/claim").json()["id"] == job["id"]

    # Without "continue on its own" the job stops, with the reset time suggested.
    job2 = owner.post(f"/api/jobs/{book}/translate", json={"providers": ["google"], "auto_resume": False}).json()
    w.post("/api/ai-worker/claim")
    res = w.post(f"/api/ai-worker/jobs/{job2['id']}/pause", json={"resume_at": reset, "message": "limit"})
    assert res.json()["outcome"] == "stopped"
    stopped = owner.get(f"/api/jobs/{job2['id']}").json()
    assert stopped["status"] == "failed" and stopped["resume_at"] == pytest.approx(reset)
    later = owner.post(f"/api/jobs/{job2['id']}/resume", json={"when": "reset"}).json()
    assert later["status"] == "queued" and later["pending"] == "translate" and later["resume_at"] == pytest.approx(reset)
    # Someone else's job is not theirs to touch.
    assert site.client("other@example.com").post(f"/api/jobs/{job2['id']}/resume", json={"when": "now"}).status_code == 404


def test_ai_jobs_have_a_daily_limit(tmp_path: Path):
    site = _site(tmp_path, limits=dataclasses.replace(Site(tmp_path / "x").settings.limits, ai_jobs_per_day=1, max_waiting_jobs=10))
    owner = site.client("reader@example.com")
    owner.post("/api/ai/providers", json={"google": {"key": GOOGLE_KEY}})
    book = _done_book(site, owner)
    assert owner.post(f"/api/jobs/{book}/translate", json={"providers": ["google"]}).status_code == 200
    res = owner.post(f"/api/jobs/{book}/translate", json={"providers": ["google"]})
    assert res.status_code == 429 and "AI jobs" in res.json()["detail"]


# -- what the providers say about their limits ---------------------------------------------------------------


def _headers(**values) -> Message:
    m = Message()
    for k, v in values.items():
        m[k.replace("_", "-")] = v
    return m


def test_limit_wait_reads_the_providers_answers():
    now = 1_000_000_000.0
    assert ai.limit_wait(_headers(retry_after="30"), "", now) == (30.0, "")
    assert ai.limit_wait(_headers(x_ratelimit_reset=str(int((now + 600) * 1000))), "", now)[0] == pytest.approx(600)
    msg = "Rate limit exceeded (limit: 10 requests per day on Free Tier). Please retry in 4h45m50s."
    assert ai.limit_wait(_headers(), msg, now) == (17150.0, "day")
    assert ai.limit_wait(_headers(), '{"retryDelay": "40s", "quotaId": "GenerateRequestsPerDayPerProject"}', now) == (40.0, "day")
    assert ai.limit_wait(_headers(), "You have exceeded your monthly limit", now) == (None, "month")


def test_next_reset_follows_each_providers_rules():
    noon_utc = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc).timestamp()
    google = dt.datetime.fromtimestamp(ai.next_reset("google", noon_utc), ai.PACIFIC)
    assert (google.day, google.hour, google.minute) == (16, 0, 5)  # midnight Pacific, after 04:00 Pacific
    openrouter = dt.datetime.fromtimestamp(ai.next_reset("openrouter", noon_utc), dt.timezone.utc)
    assert (openrouter.day, openrouter.hour) == (16, 0)
    cohere = dt.datetime.fromtimestamp(ai.next_reset("cohere", noon_utc), dt.timezone.utc)
    assert (cohere.year, cohere.month, cohere.day) == (2027, 1, 1)


def test_a_daily_limit_ends_the_run_with_its_reset_time(monkeypatch):
    message = b'{"error": {"message": "Quota exceeded: 50 requests per day on free models"}}'

    def refuse(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", _headers(), io.BytesIO(message))

    monkeypatch.setattr(ai.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(ai.time, "sleep", lambda s: None)
    store = ai.StaticKeys({"openrouter": {"key": "sk-or-test-key-1"}})
    chain = ai.ProviderChain(store, ["openrouter"], "translate")
    with pytest.raises(ai.ProviderUnavailable) as info:
        chain.chat("system", "text")
    assert info.value.kind == "quota" and info.value.resume_at == pytest.approx(ai.next_reset("openrouter", scope="utc-day"), abs=5)


def test_the_child_reports_a_pause_with_the_reset_time(tmp_path: Path, monkeypatch, capsys):
    (tmp_path / "input.epub").write_bytes(_epub(["Hello world."]))
    reset = time.time() + 7200

    def limited(self, system, user, max_tokens=4096, temperature=0.3, quick=False):
        raise ai.ProviderUnavailable("Google AI Studio: usage limit reached", kind="quota", resume_at=reset, label="Google AI Studio")

    monkeypatch.setattr(ai.ChatClient, "chat", limited)
    spec = {"task": "translate", "providers": ["google"], "keys": {"google": {"key": GOOGLE_KEY}}, "notes": "", "title": "", "authors": []}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(spec)))
    aiworker.run_child(tmp_path)
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert out[-1] == {"paused": {"resume_at": reset, "message": "Google AI Studio: usage limit reached"}}
    assert GOOGLE_KEY not in json.dumps(out)


# -- audiobooks with the user's own Google key ---------------------------------------------------------------


def test_signed_in_users_make_gemini_audiobooks_with_their_own_key(tmp_path: Path):
    site = _site(tmp_path)  # PDF2EPUB_AUDIOBOOKS=admins: the server's own voices stay with the admins
    user = site.client("reader@example.com")
    assert user.get("/api/me").json()["audiobooks"] is True
    engines = {e["id"]: e for e in user.get("/api/voices").json()["engines"]}
    assert set(engines) == {"gemini"} and engines["gemini"]["key"] == "google" and engines["gemini"]["has_key"] is False
    book = _done_book(site, user, language="he", data=make_epub())
    assert user.post(f"/api/jobs/{book}/audiobook", json={"engine": "blue", "voice": "noa"}).status_code == 403
    res = user.post(f"/api/jobs/{book}/audiobook", json={"engine": "gemini", "voice": "kore"})
    assert res.status_code == 400 and "Google AI Studio key" in res.json()["detail"]
    user.post("/api/ai/providers", json={"google": {"key": GOOGLE_KEY}})
    assert user.get("/api/voices").json()["engines"][0]["has_key"] is True
    audio = user.post(f"/api/jobs/{book}/audiobook", json={"engine": "gemini", "voice": "kore"}).json()
    assert audio["options"]["auto_resume"] is True

    row = site.db.claim_job("sandbox")
    run_action(site.settings, site.db, site.app.state.library, row["id"])  # the text to read
    voice = TestClient(site.app, base_url=BASE, headers={"Authorization": f"Bearer {VOICE_TOKEN}", "X-Voice-Worker": "server"})
    claim = voice.post("/api/voice/claim", json={"engines": ["blue", "gemini"]}).json()
    assert claim["id"] == audio["id"] and claim["keys"] == {"google": GOOGLE_KEY}
    reset = time.time() + 3 * 3600
    res = voice.post(f"/api/voice/jobs/{audio['id']}/pause", json={"resume_at": reset, "message": "Google's daily limit"})
    assert res.json()["outcome"] == "scheduled"
    job = user.get(f"/api/jobs/{audio['id']}").json()
    assert job["status"] == "queued" and job["pending"] == "speak" and job["resume_at"] == pytest.approx(reset)
    assert voice.post("/api/voice/claim", json={"engines": ["gemini"]}).status_code == 204
    assert user.post(f"/api/jobs/{audio['id']}/resume", json={"when": "now"}).json()["resume_at"] is None
    assert voice.post("/api/voice/claim", json={"engines": ["gemini"]}).json()["id"] == audio["id"]
    shutil.rmtree(tmp_path / "x", ignore_errors=True)


def test_the_ai_worker_runs_a_job_through_the_site(tmp_path: Path, monkeypatch):
    """The worker's side, against the real API: book and keys in, the child's result out (the child is faked)."""
    site = _site(tmp_path)
    owner = site.client("reader@example.com")
    owner.post("/api/ai/providers", json={"google": {"key": GOOGLE_KEY}})
    job = owner.post(f"/api/jobs/{_done_book(site, owner)}/translate", json={"providers": ["google"]}).json()
    translated = _epub(["שלום עולם."], "he")
    seen = {}

    class FakeChild:
        def __init__(self, cmd, stdin, stdout, env, text, encoding):
            self.work = Path(cmd[-1])
            seen["env"] = env
            self.stdin = io.StringIO()
            self.stdin.close = lambda: seen.setdefault("spec", json.loads(self.stdin.getvalue()))
            (self.work / "output.epub").write_bytes(translated)
            (self.work / "cache.json").write_text('{"done": 1}')
            self.stdout = iter([json.dumps({"progress": [1, 1]}) + "\n", json.dumps({"log": "Using Google AI Studio"}) + "\n",
                                json.dumps({"done": {"ai": {"changed": 1, "paragraphs": 1}, "seconds": 2}}) + "\n"])

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(aiworker.subprocess, "Popen", FakeChild)
    monkeypatch.setenv("PDF2EPUB_AI_TOKEN", AI_TOKEN)
    app_client = TestClient(site.app, base_url=BASE)
    client = aiworker.Client(BASE, AI_TOKEN, "box", transport=app_client._transport)
    aiworker.serve(client, parallel=1, poll=0, once=True)
    assert seen["spec"]["keys"] == {"google": {"key": GOOGLE_KEY, "models": {}}} and seen["spec"]["task"] == "translate"
    assert "PDF2EPUB_AI_TOKEN" not in seen["env"]  # the child never gets the worker's token
    row = site.db.job(job["id"])
    assert row["pending"] == "finalize" and row["report"]["ai"]["changed"] == 1
    assert (site.app.state.library.dir(job["id"]) / "translate-cache.json").read_text() == '{"done": 1}'

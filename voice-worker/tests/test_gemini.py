"""The Gemini engine's requests, cache and waits, without calling Google."""
import base64
import datetime as dt
import io
import json

import httpx
import numpy as np
import pytest
import soundfile as sf

from pdf2epub_voice.engines import gemini


def _wav(seconds: float) -> str:
    buf = io.BytesIO()
    sf.write(buf, np.full(int(24000 * seconds), 0.1, dtype=np.float32), 24000, format="WAV", subtype="PCM_16")
    return base64.b64encode(buf.getvalue()).decode()


def _audio_answer(seconds: float) -> httpx.Response:
    return httpx.Response(200, json={"steps": [{"type": "model_output", "content": [{"type": "audio", "data": _wav(seconds)}]}]})


def _engine(tmp_path, monkeypatch, handler, now=None):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    slept = []
    engine = gemini.GeminiEngine(tmp_path, http=httpx.Client(transport=httpx.MockTransport(handler)),
                                 sleep=slept.append, now=now, jitter=lambda: 0.0)
    lines, alive = [], []
    engine.report, engine.keepalive = lines.append, lambda: alive.append(1)
    return engine, slept, lines, alive


TEXT = "זו פסקה ראשונה בספר.\nוזו פסקה שנייה."  # 33 letters: about 2.4 s at 14 letters a second


def test_request_style_voice_and_cache(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.headers["x-goog-api-key"], json.loads(request.content)))
        return _audio_answer(2.5)

    engine, *_ = _engine(tmp_path, monkeypatch, handler)
    audio = engine.synthesize(TEXT, "he", "charon", 1.0, "standard")
    assert abs(len(audio) / 24000 - 2.5) < 0.01
    key, body = seen[0]
    assert key == "test-key" and body["model"] == gemini.MODEL
    assert body["generation_config"]["speech_config"] == [{"voice": "Charon"}]
    content = body["input"][0]["content"][0]
    assert content["text"] == "זו פסקה ראשונה בספר.\n\nוזו פסקה שנייה."  # paragraphs kept apart
    assert "Hebrew" in content["annotations"][0]["style"]
    engine.synthesize(TEXT, "he", "charon", 1.0, "standard")
    assert len(seen) == 1  # the second time comes from the cache, without a request


def test_designed_voice_is_created_once(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/voices"):
            return httpx.Response(200, json={"id": "voice_abc"})
        assert json.loads(request.content)["generation_config"]["speech_config"] == [{"voice": "voice_abc"}]
        return _audio_answer(2.5)

    engine, *_ = _engine(tmp_path, monkeypatch, handler)
    engine.synthesize(TEXT, "he", "narrator-m", 1.0, "standard")
    engine.synthesize(TEXT + " עוד משפט.", "he", "narrator-m", 1.0, "standard")
    assert sum(p.endswith("/voices") for p in calls) == 1
    assert json.loads((tmp_path / "gemini" / "voices.json").read_text())["narrator-m"] == "voice_abc"


def test_minute_limit_is_waited_out(tmp_path, monkeypatch):
    answers = [httpx.Response(429, json={"error": {"message": "slow down", "details": [{"retryDelay": "30s"}]}}), _audio_answer(2.5)]
    engine, slept, lines, alive = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0))
    engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert sum(slept) == 32 and alive  # the pause Google asked for (plus a little), telling the reader it is alive
    assert any("rate limit" in line for line in lines)


def test_daily_limit_waits_until_googles_day_starts(tmp_path, monkeypatch):
    daily = httpx.Response(429, json={"error": {"message": "quota", "details": [
        {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}, {"retryDelay": "40s"}]}})
    answers = [daily, _audio_answer(2.5)]
    # 22:00 in California: Google's day starts again at midnight Pacific (the engine adds 5 minutes)
    now = lambda: dt.datetime(2026, 12, 3, 22, 0, tzinfo=gemini.PACIFIC)
    engine, slept, lines, _ = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0), now=now)
    engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert sum(slept) == pytest.approx(2 * 3600 + 5 * 60)
    assert max(slept) <= 60  # in short steps, so the stall watchdog keeps hearing from it
    assert any("daily limit" in line for line in lines)


def test_outage_retried_then_given_up(tmp_path, monkeypatch):
    engine, slept, lines, _ = _engine(tmp_path, monkeypatch, lambda request: httpx.Response(503, json={"error": {"message": "overloaded"}}))
    with pytest.raises(RuntimeError, match="not answering"):
        engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert sum(slept) == sum(gemini.OUTAGE_PAUSES)


def test_refused_key_fails_at_once(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(403, json={"error": {"message": "API key not valid"}})

    engine, *_ = _engine(tmp_path, monkeypatch, handler)
    with pytest.raises(RuntimeError, match="refused the API key"):
        engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert len(calls) == 1


def test_truncated_answer_is_asked_again(tmp_path, monkeypatch):
    answers = [_audio_answer(0.2), _audio_answer(2.5)]
    engine, _, lines, _ = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0))
    audio = engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert abs(len(audio) / 24000 - 2.5) < 0.01 and any("asking again" in line for line in lines)


def test_daily_limit_told_only_in_the_message(tmp_path, monkeypatch):
    """Google's other wording: no details, the limit and the wait only in the message."""
    message = ("Rate limit exceeded for model gemini-3.8-flash-tts (limit: 10 requests per day on Free Tier). "
               "Please retry in 4h45m50s or upgrade your tier at https://ai.dev/rate-limit.")
    answers = [httpx.Response(429, json={"error": {"message": message, "code": "too_many_requests"}}), _audio_answer(2.5)]
    engine, slept, lines, _ = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0))
    engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert sum(slept) == 4 * 3600 + 45 * 60 + 50 + 60  # Google's own figure, plus a minute
    assert any("daily limit" in line for line in lines)


def test_durations():
    assert gemini._duration("4h45m50s") == 17150 and gemini._duration("2m") == 120 and gemini._duration("30.5s") == 30.5
    assert gemini._duration("") == 0 and gemini._duration("soon") == 0


def test_daily_start_time_varies(tmp_path, monkeypatch):
    message = "Rate limit exceeded (limit: 10 requests per day on Free Tier). Please retry in 1h."
    answers = [httpx.Response(429, json={"error": {"message": message}}), _audio_answer(2.5)]
    engine, slept, _, _ = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0))
    engine.jitter = lambda: 0.5
    engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert sum(slept) == 3600 + 60 + 0.5 * gemini.DAILY_SPREAD_HOURS * 3600


def test_first_narrators_keep_their_direction_others_follow_the_genre(tmp_path, monkeypatch):
    engine, *_ = _engine(tmp_path, monkeypatch, lambda request: httpx.Response(500))
    engine.genre = "thriller"
    assert engine.style("he", "narrator-m") == gemini.STYLE["he"]  # unchanged, so it can be compared
    assert engine.style("he", "narrator-f") == gemini.STYLE["he"]
    calm = engine.style("he", "narrator-m2")
    assert calm.startswith(gemini.NARRATION["he"]) and calm.endswith(gemini.GENRE_DIRECTION["thriller"])
    engine.genre = "nonfiction"
    assert engine.style("he", "sulafat").endswith(gemini.GENRE_DIRECTION["nonfiction"])
    engine.genre = "poetry"  # unknown: the neutral direction
    assert engine.style("en", "narrator-m2") == f"{gemini.NARRATION['en']} {gemini.GENRE_DIRECTION['']}"


def test_reading_a_job_a_daily_limit_pauses_the_job(tmp_path, monkeypatch):
    """Reading a job, a limit that lasts hours is not waited out: the site holds the book until the reset."""
    from pdf2epub_voice.engines import Paused

    message = "Rate limit exceeded (limit: 10 requests per day on Free Tier). Please retry in 4h45m50s."
    answers = [httpx.Response(429, json={"error": {"message": message}})]
    now = lambda: dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
    engine, slept, _, _ = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0), now=now)
    engine.pause_long = True
    with pytest.raises(Paused) as info:
        engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert info.value.resume_at == now().timestamp() + 4 * 3600 + 45 * 60 + 50 + 60
    assert not slept  # the worker is free for other books


def test_a_short_limit_is_still_waited_out_when_reading_a_job(tmp_path, monkeypatch):
    answers = [httpx.Response(429, json={"error": {"message": "slow down", "details": [{"retryDelay": "30s"}]}}), _audio_answer(2.5)]
    engine, slept, _, _ = _engine(tmp_path, monkeypatch, lambda request: answers.pop(0))
    engine.pause_long = True
    engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert sum(slept) == 32


def test_the_jobs_own_key_is_used_and_keeps_its_own_voices(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "credential", lambda *a: "")
    seen = []

    def handler(request):
        seen.append(request.headers["x-goog-api-key"])
        return _audio_answer(2.5)

    engine = gemini.GeminiEngine(tmp_path, http=httpx.Client(transport=httpx.MockTransport(handler)), key="owners-own-key-123")
    engine.synthesize(TEXT, "he", "kore", 1.0, "standard")
    assert seen == ["owners-own-key-123"] and engine.voices_file.startswith("voices-")
    with pytest.raises(RuntimeError, match="No Google AI Studio key"):
        gemini.GeminiEngine(tmp_path)


def test_this_computers_own_key_comes_before_the_jobs(tmp_path, monkeypatch):
    from pdf2epub_voice import engines

    monkeypatch.setenv("GEMINI_API_KEY", "this-computers-key")
    pool = engines.Engines(tmp_path, ["gemini"])
    assert pool.get("gemini", key="owners-own-key-123").key == "this-computers-key"
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setattr("pdf2epub_voice.deepdub_credentials.credential", lambda *a: "")
    assert pool.get("gemini", key="owners-own-key-123").key == "owners-own-key-123"

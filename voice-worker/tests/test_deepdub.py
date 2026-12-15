"""Deepdub requests and failures without consuming account credits."""
import httpx
import numpy as np
import pytest

from pdf2epub_voice.engines import deepdub


def test_hebrew_request_and_audio(monkeypatch):
    captured = []
    monkeypatch.setenv("DEEPDUB_API_KEY", "test-key")
    monkeypatch.delenv("DEEPDUB_REGION", raising=False)
    monkeypatch.setattr(deepdub, "decode", lambda data: np.ones(240, dtype=np.float32))
    engine = deepdub.DeepdubEngine()

    def response(request):
        import json

        captured.append((request.headers["x-api-key"], json.loads(request.content)))
        return httpx.Response(200, content=b"test-audio", headers={"content-type": "audio/mpeg"})

    engine.http = httpx.Client(transport=httpx.MockTransport(response))
    audio = engine.synthesize("שלום עולם.", "he", "flavio", 1.1, "standard")
    assert len(audio) == 240
    key, payload = captured[0]
    assert key == "test-key"
    assert payload["locale"] == "he-IL" and payload["targetText"] == "שלום עולם."
    assert payload["voicePromptId"] == deepdub.PRESETS["flavio"][0]
    assert payload["model"] == deepdub.MODEL and payload["tempo"] == 1.1


def test_credit_error_is_clear_and_not_retried(monkeypatch):
    monkeypatch.setenv("DEEPDUB_API_KEY", "secret-for-test")
    engine = deepdub.DeepdubEngine()
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(402, json={"message": "private detail"})

    engine.http = httpx.Client(transport=httpx.MockTransport(response))
    with pytest.raises(RuntimeError, match="insufficient credits") as error:
        engine.synthesize("שלום.", "he", "flavio", 1.0, "standard")
    assert len(calls) == 1 and "secret-for-test" not in str(error.value)


def test_rejects_empty_or_non_audio_response(monkeypatch):
    monkeypatch.setenv("DEEPDUB_API_KEY", "test-key")
    engine = deepdub.DeepdubEngine()
    engine.http = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"message": "not audio"})))
    with pytest.raises(RuntimeError, match="did not return audio"):
        engine.synthesize("שלום.", "he", "flavio", 1.0, "standard")

"""Issue #119 — local pipeline uses selectable remote STT + safe LAN auth."""

from __future__ import annotations

import importlib
import io
import logging
import sys
import types
import wave

import httpx
import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import remote_stt
from reachy_subconscious_expression_app.core import service_tracker
from reachy_subconscious_expression_app.webui import state_source

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        return
    except Exception:
        pass

    class AdditionalOutputs:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    fr = types.ModuleType("fastrtc")
    fr.AdditionalOutputs = AdditionalOutputs
    root = types.ModuleType("reachy_mini_conversation_app")
    ch = types.ModuleType("reachy_mini_conversation_app.conversation_handler")

    class ConversationHandler:
        def __init__(self, *a, **k):
            pass

    ch.ConversationHandler = ConversationHandler
    ch.AudioFrame = ch.HandlerOutput = ch.QueueItem = object
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    ct = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    ct.ToolDependencies = object
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _wav(seconds=0.2, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(
            (np.sin(np.linspace(0, 20, int(rate * seconds))) * 8000)
            .astype(np.int16).tobytes()
        )
    return buf.getvalue()


class _FakeResp:
    def __init__(self, text, status=200):
        self.status_code = status
        self._text = text
        self.text = text

    def json(self):
        return {"text": self._text}


def _handler(lp, **kw):
    return lp.LocalPipelineHandler(
        deps=None,
        llm_url="http://llm.example/v1",
        tts_url="http://tts.example/v1/audio/speech",
        stt_url="http://stt.example/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.example/v1/audio/transcriptions",
        **kw,
    )


@pytest.fixture
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


@pytest.mark.asyncio
async def test_primary_posts_configured_model(lp, monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    monkeypatch.setenv(remote_stt.KEY_ENV, "lan-stt-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-must-not-leave")
    h = _handler(lp)
    seen = []

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            seen.append({"url": url, **kwargs})
            return _FakeResp("[0.07][S01] Hey Riki.[1.44]")

    h._http_client = FakeClient()
    text = await h._transcribe_remote(_wav())
    assert seen and seen[0]["data"]["model"] == "moss_transcribe_diarize"
    auth = (seen[0].get("headers") or {}).get("Authorization")
    assert auth == "Bearer lan-stt-token"
    dumped = str(seen)
    assert "sk-litellm" not in dumped
    # polish_transcript is applied once in _transcribe_audio, not here.
    assert text == "[0.07][S01] Hey Riki.[1.44]"
    assert h._last_stt_backend == "primary"


@pytest.mark.asyncio
async def test_fallback_uses_own_timeout_and_whisper_models(lp, monkeypatch):
    monkeypatch.setenv(remote_stt.PRIMARY_TIMEOUT_ENV, "0.4")
    monkeypatch.setenv(remote_stt.FALLBACK_TIMEOUT_ENV, "0.9")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-must-not-leave")
    monkeypatch.delenv(remote_stt.KEY_ENV, raising=False)
    h = _handler(lp)
    seen = []

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            seen.append({"url": str(url), "timeout": kwargs.get("timeout"),
                         "data": kwargs.get("data"),
                         "headers": kwargs.get("headers")})
            if "stt-fb.example" in str(url):
                return _FakeResp("hello from fallback")
            raise httpx.TimeoutException("primary hung")

    h._http_client = FakeClient()
    text = await h._transcribe_remote(_wav())
    assert text == "hello from fallback"
    assert h._last_stt_backend == "fallback"
    primary = [s for s in seen if "stt.example" in s["url"]]
    fallback = [s for s in seen if "stt-fb.example" in s["url"]]
    assert primary and fallback
    def _read(t):
        return float(t.read) if isinstance(t, httpx.Timeout) else float(t)

    assert _read(primary[0]["timeout"]) == pytest.approx(0.4)
    assert _read(fallback[0]["timeout"]) == pytest.approx(0.9, abs=0.05)
    assert [s["data"]["model"] for s in fallback][0] in ("whisper", "whisper-1")
    assert all(
        not (s.get("headers") or {}).get("Authorization")
        for s in seen
    )


@pytest.mark.asyncio
async def test_fallback_skips_next_model_after_timeout(lp, monkeypatch):
    monkeypatch.setenv(remote_stt.FALLBACK_TIMEOUT_ENV, "0.9")
    monkeypatch.setenv(remote_stt.FALLBACK_MODEL_ENV, "whisper,whisper-1")
    h = _handler(lp)
    seen = []

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            seen.append({"url": str(url), "data": kwargs.get("data")})
            if "stt-fb.example" in str(url):
                raise httpx.TimeoutException("fallback hung")
            raise httpx.TimeoutException("primary hung")

    h._http_client = FakeClient()
    text = await h._transcribe_remote(_wav())
    assert text == ""
    fallback = [s for s in seen if "stt-fb.example" in s["url"]]
    assert len(fallback) == 1
    assert fallback[0]["data"]["model"] == "whisper"


@pytest.mark.asyncio
async def test_fallback_skips_next_model_after_connect_error(lp, monkeypatch):
    monkeypatch.setenv(remote_stt.FALLBACK_MODEL_ENV, "whisper,whisper-1")
    h = _handler(lp)
    seen = []

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            seen.append(str(url))
            if "stt-fb.example" in str(url):
                raise httpx.ConnectError("fallback refused")
            raise httpx.ConnectError("primary refused")

    h._http_client = FakeClient()
    assert await h._transcribe_remote(_wav()) == ""
    assert sum(1 for u in seen if "stt-fb.example" in u) == 1


@pytest.mark.asyncio
async def test_fallback_shares_one_deadline_across_models(lp, monkeypatch):
    monkeypatch.setenv(remote_stt.FALLBACK_TIMEOUT_ENV, "0.9")
    monkeypatch.setenv(remote_stt.FALLBACK_MODEL_ENV, "whisper,whisper-1")
    h = _handler(lp)
    timeouts = []

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            if "stt-fb.example" not in str(url):
                raise httpx.TimeoutException("primary hung")
            t = kwargs.get("timeout")
            timeouts.append(float(t.read) if isinstance(t, httpx.Timeout) else float(t))
            if len(timeouts) == 1:
                await __import__("asyncio").sleep(0.2)
                return _FakeResp("", status=500)
            return _FakeResp("hello from second model")

    h._http_client = FakeClient()
    text = await h._transcribe_remote(_wav())
    assert text == "hello from second model"
    assert len(timeouts) == 2
    assert timeouts[0] == pytest.approx(0.9, abs=0.05)
    assert timeouts[1] < 0.8
    assert timeouts[1] > 0.5


@pytest.mark.asyncio
async def test_transcribe_audio_polishes_once(lp, monkeypatch):
    h = _handler(lp)

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            return _FakeResp("[0.07][S01] Hey Riki.[1.44]")

    h._http_client = FakeClient()
    calls = []
    real = remote_stt.polish_transcript

    def spy(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(lp.remote_stt, "polish_transcript", spy)
    assert await h._transcribe_audio(_wav()) == "[S01] Hey Reachy."
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_transcribe_audio_logs_backend_and_latency(lp, caplog, monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    h = _handler(lp)

    class FakeClient:
        is_closed = False

        async def post(self, url, **kwargs):
            return _FakeResp("hello")

    h._http_client = FakeClient()
    caplog.set_level(logging.INFO)
    assert await h._transcribe_audio(_wav()) == "hello"
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "backend=primary" in joined
    assert "elapsed=" in joined
    assert "10.0." not in joined


def test_service_tracker_label_follows_model(monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    monkeypatch.setenv(remote_stt.PRIMARY_LABEL_ENV, "MOSS diarize")
    monkeypatch.setenv("LOCAL_STT_URL", "http://stt.example:9002/v1")
    tracker = service_tracker.ServiceTracker()
    svc = tracker.get_service("local_stt")
    assert svc is not None
    assert "MOSS" in svc.name
    assert "Whisper STT" not in (svc.name + svc.details)
    assert "10.0." not in (svc.name + svc.details + svc.endpoint)


def test_state_source_notes_have_no_lan_ip(monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    monkeypatch.setenv(remote_stt.PRIMARY_LABEL_ENV, "MOSS diarize")
    local = next(b for b in state_source.backends() if b.name == "local")
    assert "MOSS" in local.notes or "MOSS" in local.label
    assert "10.0." not in local.notes
    assert "10.0." not in local.label

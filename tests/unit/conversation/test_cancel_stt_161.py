"""Issue #161 — cancel-then-next-turn, STT name passthrough, 429, simulate filter.

TDD: after a cancelled stream the next LLM turn must succeed (fresh HTTP
client). moss-diarize is sent as-is. 429 retries with a short backoff.
/simulate/text applies the same noise filter as a live turn.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import sys
import types

import httpx
import pytest

from reachy_subconscious_expression_app.conversation import remote_stt

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        import reachy_mini_conversation_app.tools.core_tools as ct
        if not hasattr(ct, "ToolDependencies"):
            ct.ToolDependencies = object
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
    ct.ALL_TOOLS = {}
    ct.ALL_TOOL_SPECS = []
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


class _FakeTTS:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 32


class _HangSSE:
    """Open stream that only ends when aclosed — models a cancelled turn."""

    status_code = 200

    def __init__(self, client):
        self._client = client
        self.closed = False
        self._closed = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        await self.aclose()
        return False

    async def aclose(self):
        self.closed = True
        # Live httpx: the client stays open, but the pool is dead.
        self._client.poisoned = True
        self._closed.set()

    async def aiter_lines(self):
        while not self.closed:
            try:
                await asyncio.wait_for(self._closed.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                continue


class _GoodSSE:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        yield _sse({"choices": [{"delta": {"content": "Hi there."}}]})
        yield "data: [DONE]"


class _StatusSSE:
    def __init__(self, status_code, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = dict(headers or {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return self._body

    async def aiter_lines(self):
        if False:
            yield ""


class _UsageSSE(_GoodSSE):
    headers = {
        "x-ratelimit-remaining-tokens": "7900",
        "x-litellm-model-id": "gemini-3.1-flash-lite",
    }

    async def aiter_lines(self):
        yield _sse({"choices": [{"delta": {"content": "Hi there."}}]})
        yield _sse({"usage": {"prompt_tokens": 120, "completion_tokens": 8}})
        yield "data: [DONE]"


# ---- 1. cancel then next turn -------------------------------------------


@pytest.mark.asyncio
async def test_cancel_then_next_turn_succeeds(lp, monkeypatch):
    """Regression: cancelled stream must not poison the next LLM call."""
    created: list[object] = []

    class _Client:
        def __init__(self, *a, **k):
            self.is_closed = False
            self.poisoned = False
            self.id = len(created) + 1
            created.append(self)

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            if self.poisoned:
                raise httpx.ConnectError("")
            if self.id == 1:
                return _HangSSE(self)
            return _GoodSSE()

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(lp.httpx, "AsyncClient", _Client)
    h = _handler(lp)
    spoken: list[str] = []

    async def capture(sentence, gen=None, target=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    h._http_client = _Client()
    first = asyncio.create_task(h._run_llm_and_tts("first"))
    h._current_turn_task = first
    await asyncio.sleep(0.05)
    await h.inject_text("user", "second")
    await asyncio.wait_for(h._current_turn_task, timeout=2.0)
    assert any("Hi there" in s for s in spoken)
    assert not any("trouble thinking" in s.lower() for s in spoken)
    assert len(created) >= 2


@pytest.mark.asyncio
async def test_connect_error_logs_type_and_repr(lp, caplog):
    h = _handler(lp)

    class _Boom:
        is_closed = False

        def stream(self, method, url, **kwargs):
            raise httpx.ConnectError("")

    async def capture(sentence, gen=None, target=None):
        return None

    h._stream_tts_sentence = capture
    h._http_client = _Boom()
    with caplog.at_level(logging.WARNING, logger=lp.logger.name):
        await h._run_llm_and_tts("hello")
    blob = " ".join(r.message for r in caplog.records)
    assert "ConnectError" in blob
    assert "ConnectError(" in blob or "''" in blob or '""' in blob


@pytest.mark.asyncio
async def test_429_retries_with_short_backoff(lp, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_FIRST_CONTENT_S", "2")
    monkeypatch.setenv("LOCAL_LLM_STREAM_DEADLINE_S", "4")
    h = _handler(lp)
    hits = {"n": 0}
    spoken: list[str] = []
    slept: list[float] = []

    async def capture(sentence, gen=None, target=None):
        spoken.append(sentence)

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            hits["n"] += 1
            if hits["n"] == 1:
                return _StatusSSE(429, b"rate limited")
            return _GoodSSE()

    h._stream_tts_sentence = capture
    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    t0 = asyncio.get_event_loop().time()
    await h._run_llm_and_tts("hello")
    elapsed = asyncio.get_event_loop().time() - t0
    assert hits["n"] == 2
    assert slept and slept[0] <= 0.5
    assert elapsed < 1.5
    assert any("Hi there" in s for s in spoken)


# ---- 1b. 429 fallback model + retry-after --------------------------------


def _capture_handler(lp, monkeypatch, fallback=None):
    monkeypatch.setenv("LOCAL_LLM_FIRST_CONTENT_S", "2")
    monkeypatch.setenv("LOCAL_LLM_STREAM_DEADLINE_S", "4")
    if fallback is None:
        monkeypatch.delenv("LOCAL_LLM_FALLBACK_MODEL", raising=False)
        monkeypatch.delenv("LOCAL_LLM_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", fallback)
        monkeypatch.delenv("LOCAL_LLM_FALLBACK", raising=False)
    h = _handler(lp)
    spoken: list[str] = []

    async def capture(sentence, gen=None, target=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    return h, spoken


@pytest.mark.asyncio
async def test_429_then_fallback_succeeds(lp, monkeypatch, caplog):
    h, spoken = _capture_handler(lp, monkeypatch, "gemini-3.1-flash-lite")
    assert h._llm_fallback_model == "gemini-3.1-flash-lite"
    models: list[str] = []
    slept: list[float] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            model = (kwargs.get("json") or {}).get("model")
            models.append(model)
            if model != "gemini-3.1-flash-lite":
                return _StatusSSE(429, b"rate limited")
            return _GoodSSE()

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        await h._run_llm_and_tts("hello")
    assert "gemini-3.1-flash-lite" in models
    assert "auxiliary" not in models
    assert not slept or max(slept) < 0.5
    assert any("Hi there" in s for s in spoken)
    turn = " ".join(r.message for r in caplog.records if "Local pipeline turn " in r.message)
    assert "model_id=" in turn
    assert "gemini-3.1-flash-lite" in turn


@pytest.mark.asyncio
async def test_fallback_unset_keeps_old_429_backoff(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    assert not h._llm_fallback_model
    hits = {"n": 0}
    models: list[str] = []
    slept: list[float] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            models.append((kwargs.get("json") or {}).get("model"))
            hits["n"] += 1
            if hits["n"] == 1:
                return _StatusSSE(429, b"rate limited")
            return _GoodSSE()

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    await h._run_llm_and_tts("hello")
    assert hits["n"] == 2
    assert len(set(models)) == 1
    assert slept and slept[0] <= 0.5
    assert any("Hi there" in s for s in spoken)


@pytest.mark.asyncio
async def test_fallback_also_failing_speaks_apology(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, "gemini-3.1-flash-lite")
    models: list[str] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            models.append((kwargs.get("json") or {}).get("model"))
            return _StatusSSE(429, b"rate limited")

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    await h._run_llm_and_tts("hello")
    assert "gemini-3.1-flash-lite" in models
    assert any("trouble thinking" in s.lower() for s in spoken)


@pytest.mark.asyncio
async def test_short_retry_after_retries_primary(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, "gemini-3.1-flash-lite")
    models: list[str] = []
    slept: list[float] = []

    class _Rec:
        is_closed = False
        n = 0

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            model = (kwargs.get("json") or {}).get("model")
            models.append(model)
            self.n += 1
            if self.n == 1:
                return _StatusSSE(429, b"rate limited", {"retry-after": "1"})
            return _GoodSSE()

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    await h._run_llm_and_tts("hello")
    assert models.count(h._llm_model) >= 2
    assert "gemini-3.1-flash-lite" not in models
    assert slept and slept[0] <= 2.0
    assert any("Hi there" in s for s in spoken)


@pytest.mark.asyncio
async def test_long_retry_after_goes_to_fallback(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, "gemini-3.1-flash-lite")
    models: list[str] = []
    slept: list[float] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            model = (kwargs.get("json") or {}).get("model")
            models.append(model)
            if model != "gemini-3.1-flash-lite":
                return _StatusSSE(429, b"rate limited", {
                    "retry-after": "5",
                    "x-ratelimit-remaining-tokens": "0",
                })
            return _GoodSSE()

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    t0 = asyncio.get_event_loop().time()
    await h._run_llm_and_tts("hello")
    elapsed = asyncio.get_event_loop().time() - t0
    assert models[0] != "gemini-3.1-flash-lite"
    assert "gemini-3.1-flash-lite" in models
    assert not any(d >= 2.0 for d in slept)
    assert elapsed < 1.5
    assert any("Hi there" in s for s in spoken)


@pytest.mark.asyncio
async def test_turn_logs_tokens_and_ratelimit(lp, monkeypatch, caplog):
    h, spoken = _capture_handler(lp, monkeypatch, None)

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            payload = kwargs.get("json") or {}
            assert payload.get("stream_options") == {"include_usage": True}
            return _UsageSSE()

    h._http_client = _Rec()
    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        await h._run_llm_and_tts("hello")
    blob = " ".join(r.message for r in caplog.records)
    assert "prompt_tokens=120" in blob
    assert "completion_tokens=8" in blob
    assert "remaining_tokens=7900" in blob
    assert any("Hi there" in s for s in spoken)


# ---- 2. STT model name unchanged ----------------------------------------


def test_stt_model_is_sent_unchanged(monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    assert remote_stt.remote_model() == "moss-diarize"
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss_transcribe_diarize")
    assert remote_stt.remote_model() == "moss_transcribe_diarize"
    src = inspect.getsource(remote_stt.remote_model)
    assert "MODEL_ALIASES" not in src


# ---- 3. simulate/text noise filter --------------------------------------


def test_simulate_text_skips_noise(monkeypatch):
    from fastapi.testclient import TestClient
    import reachy_subconscious_expression_app.webui.server as server
    from reachy_subconscious_expression_app.agents import completion_handler

    calls: list[tuple[str, str]] = []

    def fake_inject(text, role="user"):
        calls.append((text, role))

    monkeypatch.setattr(completion_handler, "_inject_into_live_conv", fake_inject)
    client = TestClient(server.app)
    r = client.post("/simulate/text", data={"text": "[sniff]"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("ok") is True
    assert body.get("skipped") == "noise-or-filler"
    assert calls == []
    r2 = client.post("/simulate/text", data={"text": "Hello there."})
    assert r2.status_code == 200
    assert calls == [("Hello there.", "user")]

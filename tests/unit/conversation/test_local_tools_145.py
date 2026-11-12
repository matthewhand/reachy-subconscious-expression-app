"""Issue #145 — local voice pipeline must pass chat tools and handle streams.

TDD: payload advertises installed tools; streamed delta.tool_calls are
assembled and dispatched via the registry; set_mode(sleep) writes a sleep
request. No phrase matching. MOSS STT is single-flight per conversation.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import io
import json
import sys
import types
import wave

import numpy as np
import pytest

from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool
from reachy_subconscious_expression_app.core import live_contracts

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


def _core():
    import reachy_mini_conversation_app.tools.core_tools as core
    if not hasattr(core, "ALL_TOOLS"):
        core.ALL_TOOLS = {}
    if not hasattr(core, "ALL_TOOL_SPECS"):
        core.ALL_TOOL_SPECS = []
    return core


def _install_set_mode(sleep_signal=None):
    core = _core()
    saved = (dict(core.ALL_TOOLS), list(core.ALL_TOOL_SPECS))
    tool = SetModeTool(sleep_signal=sleep_signal)
    core.ALL_TOOLS = {**core.ALL_TOOLS, tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in core.ALL_TOOL_SPECS if s.get("name") != "set_mode"]
        + [tool.spec()]
    )
    return core, saved, tool


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )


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


def test_llm_payload_includes_installed_tools_openai_format(lp):
    core, saved, _tool = _install_set_mode()
    try:
        h = _handler(lp)
        payload = h._llm_request_payload("hello")
        assert payload["tool_choice"] == "auto"
        tools = payload["tools"]
        assert tools, "installed chat tools must be advertised"
        assert all(t.get("type") == "function" for t in tools)
        names = [t["function"]["name"] for t in tools]
        assert "set_mode" in names
        mode = next(t for t in tools if t["function"]["name"] == "set_mode")
        assert "function" in mode
        assert mode["function"]["parameters"]["properties"]["mode"]["enum"]
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_assemble_streamed_tool_call_deltas(lp):
    acc: dict = {}
    lp.merge_tool_call_delta(acc, [{
        "index": 0, "id": "call_sleep", "type": "function",
        "function": {"name": "set_mode", "arguments": ""},
    }])
    lp.merge_tool_call_delta(acc, [{
        "index": 0, "function": {"arguments": '{"mode":'},
    }])
    lp.merge_tool_call_delta(acc, [{
        "index": 0, "function": {"arguments": '"sleep"}'},
    }])
    calls = lp.finished_tool_calls(acc)
    assert calls == [{
        "id": "call_sleep",
        "name": "set_mode",
        "arguments": '{"mode":"sleep"}',
    }]


def test_no_phrase_matching_in_local_pipeline(lp):
    """Mode routing is LLM tools. SentenceChunker may import re; dispatch must not."""
    for meth in (
        lp.LocalPipelineHandler._run_llm_and_tts,
        lp.LocalPipelineHandler._apply_tool_calls,
        lp.LocalPipelineHandler._dispatch_registry_tool,
    ):
        src = inspect.getsource(meth).lower()
        for phrase in ("go to sleep", "nap time", "goodnight"):
            assert phrase not in src
        for fn in ("re.search", "re.match", "re.findall", "re.compile"):
            assert fn not in src


class _FakeLLM:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeTTS:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        if False:
            yield b""


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


def _set_mode_sleep_streams():
    tool_lines = [
        _sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": "call_sleep", "type": "function",
            "function": {"name": "se", "arguments": ""},
        }]}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0, "function": {"name": "t_mode", "arguments": '{"mode":'},
        }]}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0, "function": {"arguments": '"sleep"}'},
        }]}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        "data: [DONE]",
    ]
    speak_lines = [
        _sse({"choices": [{"delta": {"content": "Going to sleep now."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]
    return [tool_lines, speak_lines]


def _recording_client(payloads, streams):
    class _Client:
        is_closed = False

        def stream(self, method, url, **kwargs):
            payloads.append(kwargs.get("json") or {})
            if "chat/completions" in str(url):
                return _FakeLLM(streams.pop(0))
            return _FakeTTS()

    return _Client()


@pytest.mark.asyncio
async def test_streamed_set_mode_sleep_writes_sleep_request(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")

    core, saved, _tool = _install_set_mode()
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "go to sleep"}]
        payloads: list[dict] = []
        h._http_client = _recording_client(payloads, _set_mode_sleep_streams())
        await h._run_llm_and_tts("go to sleep")

        assert payloads
        first = payloads[0]
        assert first["tool_choice"] == "auto"
        assert any(
            t.get("function", {}).get("name") == "set_mode"
            for t in first.get("tools") or []
        )
        chats = [p for p in payloads if "messages" in p]
        assert len(chats) == 1
        tool_msg = next(
            m for m in h.conversation_history if m.get("role") == "tool")
        assert tool_msg.get("tool_call_id") == "call_sleep"
        body = json.loads(tool_msg["content"])
        assert body.get("ok") is True

        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert got and got[0][0] == live_contracts.VERB_SLEEP
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_follow_up_keeps_tool_results_when_history_is_tiny(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    monkeypatch.setenv("LOCAL_LLM_HISTORY", "1")
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")

    class _Report:
        name = "report_settings"

        def spec(self):
            return {
                "type": "function", "name": self.name,
                "description": "Read settings",
                "parameters": {"type": "object", "properties": {}},
            }

        def __call__(self, deps=None, **kw):
            return {"ok": True, "volume_pct": 40, "say": "Volume 40."}

    core = _core()
    saved = (dict(core.ALL_TOOLS), list(core.ALL_TOOL_SPECS))
    core.ALL_TOOLS = {**core.ALL_TOOLS, _Report.name: _Report()}
    core.ALL_TOOL_SPECS = (
        [s for s in core.ALL_TOOL_SPECS if s.get("name") != _Report.name]
        + [_Report().spec()]
    )
    try:
        h = _handler(lp)
        h.conversation_history = (
            [{"role": "user", "content": f"old{i}"} for i in range(8)]
            + [{"role": "user", "content": "what are your settings"}]
        )
        payloads: list[dict] = []
        first = [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_rep", "type": "function",
                "function": {"name": "report_settings", "arguments": "{}"},
            }]}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
            "data: [DONE]",
        ]
        follow = [
            _sse({"choices": [{"delta": {"content": "Volume is 40."}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ]
        h._http_client = _recording_client(payloads, [first, follow])
        await h._run_llm_and_tts("what are your settings")
        assert len(payloads) >= 2
        follow_body = payloads[1]
        roles = [m.get("role") for m in follow_body.get("messages") or []]
        assert "tool" in roles
        assert any(
            m.get("role") == "assistant" and m.get("tool_calls")
            for m in follow_body.get("messages") or []
        )
        tool_msg = next(m for m in follow_body["messages"] if m.get("role") == "tool")
        assert tool_msg.get("tool_call_id") == "call_rep"
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_no_tool_call_path_still_speaks_content(lp):
    h = _handler(lp)
    spoken: list[str] = []

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    lines = [
        _sse({"choices": [{"delta": {"content": "Hello there."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]

    class _Client:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(lines)
            return _FakeTTS()

    h._http_client = _Client()
    await h._run_llm_and_tts("hi")
    assert any("Hello" in s for s in spoken)
    assert h.conversation_history[-1]["role"] == "assistant"


class _HangThenOk:
    def __init__(self):
        self.started = asyncio.Event()
        self.posts = 0
        self.cancelled = 0

    async def post(self, url, **kw):
        self.posts += 1
        n = self.posts
        if n == 1:
            self.started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        class _R:
            status_code = 200
            text = "ok"

            def json(self):
                return {"text": "newer segment"}
        return _R()


@pytest.mark.asyncio
async def test_moss_single_flight_newer_cancels_older(lp, monkeypatch):
    monkeypatch.setenv("LOCAL_STT_MODE", "remote")
    monkeypatch.setenv("LOCAL_STT_URL", "http://stt.test/v1")
    h = _handler(lp)
    fake = _HangThenOk()
    h._http_client = fake
    wav = _wav()
    first = asyncio.create_task(h._transcribe_remote(wav))
    await asyncio.wait_for(fake.started.wait(), timeout=1)
    second = asyncio.create_task(h._transcribe_remote(wav))
    older, newer = await asyncio.gather(first, second)
    assert older == ""
    assert newer == "newer segment"
    assert fake.cancelled >= 1
    assert fake.posts == 2

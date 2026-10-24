"""Issue #153 — wall-clock LLM stream deadlines, close-on-cancel, stall log.

TDD with fake SSE: stall after 200, keep-alive-only, reasoning-only, a slow
but valid stream, and an empty/hanging follow-up. Keep-alives must not reset
the clock. Cancelling must aclose the HTTP stream. One structured log line,
no message content.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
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
        yield b"\x00\x00" * 48


class _FakeSSE:
    """HTTP 200 SSE stream. Optional hang / keep-alive / reasoning loop."""

    def __init__(self, lines=(), *, hang=False, keepalive=False,
                 reasoning=False, delay_s=0.0, status_code=200):
        self.status_code = status_code
        self._lines = list(lines)
        self.hang = hang
        self.keepalive = keepalive
        self.reasoning = reasoning
        self.delay_s = delay_s
        self.closed = False
        self._closed = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        await self.aclose()
        return False

    async def aread(self):
        return b""

    async def aclose(self):
        self.closed = True
        self._closed.set()

    async def aiter_lines(self):
        for line in self._lines:
            if self.closed:
                return
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            if self.closed:
                return
            yield line
        if not (self.hang or self.keepalive or self.reasoning):
            return
        while not self.closed:
            if self.keepalive:
                yield ": keepalive"
            elif self.reasoning:
                yield _sse({"choices": [{"delta": {
                    "reasoning_content": "hidden-chain-should-not-be-logged",
                }}]})
            try:
                await asyncio.wait_for(self._closed.wait(), timeout=0.02)
            except asyncio.TimeoutError:
                continue


def _tiny_deadlines(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_FIRST_CONTENT_S", "0.08")
    monkeypatch.setenv("LOCAL_LLM_STREAM_DEADLINE_S", "0.25")
    monkeypatch.setenv("LOCAL_LLM_FOLLOWUP_DEADLINE_S", "0.08")


def _install_set_mode():
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = SetModeTool()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != "set_mode"]
        + [tool.spec()]
    )
    return core, saved


def _clear_sleep(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")


def _client(streams):
    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                if not streams:
                    raise AssertionError("unexpected extra LLM stream request")
                return streams.pop(0)
            return _FakeTTS()

    return _Rec()


@pytest.mark.asyncio
async def test_stall_after_200_speaks_fallback_and_closes(lp, monkeypatch):
    _tiny_deadlines(monkeypatch)
    h = _handler(lp)
    spoken: list[str] = []
    stall = _FakeSSE(hang=True)

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    h._http_client = _client([stall])
    t0 = asyncio.get_event_loop().time()
    await h._run_llm_and_tts("hello")
    elapsed = asyncio.get_event_loop().time() - t0
    assert elapsed < 1.5
    assert spoken
    assert any("trouble thinking" in s.lower() for s in spoken)
    assert stall.closed is True


@pytest.mark.asyncio
async def test_keepalive_only_does_not_reset_deadline(lp, monkeypatch):
    _tiny_deadlines(monkeypatch)
    h = _handler(lp)
    spoken: list[str] = []
    stream = _FakeSSE(keepalive=True)

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    h._http_client = _client([stream])
    await h._run_llm_and_tts("hello")
    assert any("trouble thinking" in s.lower() for s in spoken)
    assert stream.closed is True


@pytest.mark.asyncio
async def test_reasoning_only_does_not_count_as_content(lp, monkeypatch):
    _tiny_deadlines(monkeypatch)
    h = _handler(lp)
    spoken: list[str] = []
    stream = _FakeSSE(reasoning=True)

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    h._http_client = _client([stream])
    await h._run_llm_and_tts("hello")
    assert any("trouble thinking" in s.lower() for s in spoken)
    joined = " ".join(spoken).lower()
    assert "hidden-chain" not in joined
    assert stream.closed is True


@pytest.mark.asyncio
async def test_slow_but_valid_stream_speaks_content(lp, monkeypatch):
    _tiny_deadlines(monkeypatch)
    h = _handler(lp)
    spoken: list[str] = []
    stream = _FakeSSE([
        _sse({"choices": [{"delta": {"content": "Hello there."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ], delay_s=0.03)

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    h._http_client = _client([stream])
    await h._run_llm_and_tts("hello")
    assert any("Hello there." in s for s in spoken)
    assert not any("trouble thinking" in s.lower() for s in spoken)


@pytest.mark.asyncio
async def test_empty_follow_up_deadline_speaks_fallback_line(
        lp, tmp_path, monkeypatch):
    _tiny_deadlines(monkeypatch)
    _clear_sleep(tmp_path, monkeypatch)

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

    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), _Report.name: _Report()}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != _Report.name]
        + [_Report().spec()]
    )
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "settings"}]
        spoken: list[str] = []
        first = _FakeSSE([
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_rep", "type": "function",
                "function": {"name": "report_settings",
                             "arguments": "{}"},
            }]}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
            "data: [DONE]",
        ])
        follow = _FakeSSE(keepalive=True)

        async def capture(sentence, gen=None):
            spoken.append(sentence)
            h._note_tts_queued(int(0.2 * 16000), 16000)

        h._stream_tts_sentence = capture
        h._http_client = _client([first, follow, _FakeSSE(hang=True)])
        await h._run_llm_and_tts("settings")
        assert spoken, spoken
        assert follow.closed is True
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


@pytest.mark.asyncio
async def test_stream_diag_is_one_structured_line(lp, monkeypatch, caplog):
    _tiny_deadlines(monkeypatch)
    h = _handler(lp)
    stream = _FakeSSE(keepalive=True)

    async def capture(sentence, gen=None):
        return None

    h._stream_tts_sentence = capture
    h._http_client = _client([stream])
    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        await h._run_llm_and_tts("hello")
    diags = [r.message for r in caplog.records
             if "LLM stream" in r.message and "chunks=" in r.message]
    assert len(diags) == 1, diags
    line = diags[0]
    for key in ("chunks=", "bytes=", "keepalives=", "reasoning=",
                "t_first_frame=", "t_first_content=", "finish_reason=",
                "deadline="):
        assert key in line, line
    assert "keepalive" not in line.lower() or "keepalives=" in line
    assert "hello" not in line.lower()
    assert "secret" not in line.lower()
    assert "trouble thinking" not in line.lower()
    starts = [r.message for r in caplog.records
              if "starting (chars=" in r.message]
    assert starts, caplog.messages
    assert "hello" not in starts[0].lower()


@pytest.mark.asyncio
async def test_cancel_closes_http_stream(lp, monkeypatch):
    h = _handler(lp)
    stream = _FakeSSE(hang=True)

    async def capture(sentence, gen=None):
        return None

    h._stream_tts_sentence = capture
    h._http_client = _client([stream])
    task = asyncio.create_task(h._run_llm_and_tts("hello"))
    await asyncio.sleep(0.03)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed is True


def test_deadline_defaults_are_wall_clock_seconds(lp, monkeypatch):
    monkeypatch.delenv("LOCAL_LLM_FIRST_CONTENT_S", raising=False)
    monkeypatch.delenv("LOCAL_LLM_STREAM_DEADLINE_S", raising=False)
    monkeypatch.delenv("LOCAL_LLM_FOLLOWUP_DEADLINE_S", raising=False)
    assert lp.llm_first_content_s() == pytest.approx(12.0)
    assert lp.llm_stream_deadline_s() == pytest.approx(30.0)
    assert lp.llm_followup_deadline_s() == pytest.approx(6.0)
    monkeypatch.setenv("LOCAL_LLM_FIRST_CONTENT_S", "0.08")
    monkeypatch.setenv("LOCAL_LLM_STREAM_DEADLINE_S", "bogus")
    monkeypatch.setenv("LOCAL_LLM_FOLLOWUP_DEADLINE_S", "6")
    assert lp.llm_first_content_s() == pytest.approx(0.08)
    assert lp.llm_stream_deadline_s() == pytest.approx(30.0)
    assert lp.llm_followup_deadline_s() == pytest.approx(6.0)


def test_no_phrase_matching_in_deadline_path(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._run_llm_and_tts).lower()
    src += inspect.getsource(lp.LocalPipelineHandler._consume_chat_sse).lower()
    for phrase in ("go to sleep", "nap time", "goodnight"):
        assert phrase not in src

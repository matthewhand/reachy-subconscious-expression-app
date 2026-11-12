"""Issue #151 — Groq follow-up keeps tools, spoken fallbacks, greeting barge.

TDD: follow-up after a tool call must advertise tools with tool_choice none;
empty / 400 follow-up speaks a fixed line; sleep flush waits for that
playback; tool reliability is description-only (no phrase matching).
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool
from reachy_subconscious_expression_app.conscious.conv_sleep_tool import GoToSleepTool
from reachy_subconscious_expression_app.core import barge_signal, live_contracts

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


class _FakeLLM:
    def __init__(self, lines, status_code=200):
        self.status_code = status_code
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return b"HarmonyError: failed to render tokens with harmony"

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
        yield b"\x00\x00" * 48


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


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


class _ReportSettings:
    name = "report_settings"

    def spec(self):
        return {
            "type": "function", "name": self.name,
            "description": "Read settings and summarise them aloud.",
            "parameters": {"type": "object", "properties": {}},
        }

    def __call__(self, deps=None, **kw):
        return {"ok": True, "volume_pct": 40, "say": "Volume 40 percent."}


def _install_report():
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = _ReportSettings()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != tool.name]
        + [tool.spec()]
    )
    return core, saved


def _report_tool_streams(*, follow_lines=None):
    first = [
        _sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": "call_rep", "type": "function",
            "function": {"name": "report_settings", "arguments": "{}"},
        }]}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        "data: [DONE]",
    ]
    follow = follow_lines if follow_lines is not None else [
        _sse({"choices": [{"delta": {"content": "Volume is 40 percent."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]
    return [first, follow]


def _sleep_tool_streams(*, follow_lines=None):
    first = [
        _sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": "call_sleep", "type": "function",
            "function": {"name": "set_mode",
                         "arguments": '{"mode":"sleep"}'},
        }]}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        "data: [DONE]",
    ]
    follow = follow_lines if follow_lines is not None else [
        _sse({"choices": [{"delta": {"content": "Okay, sleeping."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]
    return [first, follow]


def _clear_sleep(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")


@pytest.mark.asyncio
async def test_follow_up_keeps_tools_tool_choice_none(lp, tmp_path, monkeypatch):
    _clear_sleep(tmp_path, monkeypatch)
    core, saved = _install_report()
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "what are your settings"}]
        payloads: list[dict] = []
        streams = _report_tool_streams()

        class _Rec:
            is_closed = False

            def stream(self, method, url, **kwargs):
                body = kwargs.get("json") or {}
                if "chat/completions" in str(url):
                    payloads.append(body)
                    return _FakeLLM(streams.pop(0))
                return _FakeTTS()

        h._http_client = _Rec()
        await h._run_llm_and_tts("what are your settings")
        assert len(payloads) >= 2
        follow = payloads[1]
        assert follow.get("tools"), follow
        assert follow.get("tool_choice") == "none"
        names = [t.get("function", {}).get("name") for t in follow["tools"]]
        assert "report_settings" in names
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


@pytest.mark.asyncio
async def test_follow_up_400_speaks_sleep_fallback_then_flushes(
        lp, tmp_path, monkeypatch):
    _clear_sleep(tmp_path, monkeypatch)
    core, saved = _install_set_mode()
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        spoken: list[str] = []
        slept: list[float] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)
            h._note_tts_queued(int(0.4 * 16000), 16000)

        h._stream_tts_sentence = capture
        streams = _sleep_tool_streams(follow_lines=[])

        class _Rec:
            is_closed = False
            _n = 0

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    self._n += 1
                    if self._n == 1:
                        return _FakeLLM(streams[0])
                    return _FakeLLM([], status_code=400)
                return _FakeTTS()

        h._http_client = _Rec()
        real_sleep = asyncio.sleep

        async def spy_sleep(delay, *a, **k):
            slept.append(float(delay))
            await real_sleep(0)

        monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
        await h._run_llm_and_tts("please rest")
        assert any("sleep" in s.lower() for s in spoken), spoken
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert got and got[0][0] == live_contracts.VERB_SLEEP
        assert any(0.55 <= s <= 10.0 for s in slept), slept
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


@pytest.mark.asyncio
async def test_empty_follow_up_after_tool_error_is_not_silent(lp, monkeypatch):
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))

    class _Boom:
        name = "delegate_to_hermes_core"

        def spec(self):
            return {
                "type": "function", "name": self.name,
                "description": "delegate",
                "parameters": {"type": "object", "properties": {}},
            }

        def __call__(self, deps=None, **kw):
            raise RuntimeError("hermes down")

    tool = _Boom()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != tool.name]
        + [tool.spec()]
    )
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "what time is it"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)

        h._stream_tts_sentence = capture
        first = [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_h", "type": "function",
                "function": {"name": "delegate_to_hermes_core",
                             "arguments": '{"task":"time"}'},
            }]}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
            "data: [DONE]",
        ]
        empty = [
            _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ]
        streams = [first, empty, empty]

        class _Rec:
            is_closed = False

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    return _FakeLLM(streams.pop(0))
                return _FakeTTS()

        h._http_client = _Rec()
        await h._run_llm_and_tts("what time is it")
        assert spoken, "tool error + empty follow-up must speak a fallback"
        assert all("sleep" not in s.lower() for s in spoken)
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_tts_playing_includes_external_own_speech(lp):
    barge_signal.reset_for_tests()
    h = _handler(lp)
    now = h._now()
    assert h._tts_playing(now) is False
    barge_signal.note_own_speech(2.0, now=now)
    assert h._tts_playing(now) is True
    assert h._tts_playing(now + 3.0) is False
    barge_signal.reset_for_tests()


def test_normalize_tts_text_maps_unicode_hyphens(lp):
    raw = "go\u2011to\u2010sleep\u2013now"
    assert lp.normalize_tts_text(raw) == "go-to-sleep-now"


def test_sleep_tool_descriptions_require_a_call():
    mode = SetModeTool().description.lower()
    sleep = GoToSleepTool().description.lower()
    for text in (mode, sleep):
        assert "quiet" in text or "rest" in text
        assert "call" in text
    assert "go to sleep" in mode or "sleep" in mode


def test_hermes_descriptions_are_for_long_tasks_only():
    from reachy_subconscious_expression_app.conscious import conv_agent_tool as cat
    blob = " ".join((
        cat._DESCRIPTION_CORE, cat._DESCRIPTION_SECONDARY,
        cat._DESCRIPTION_GENERIC,
    )).lower()
    assert "multi-step" in blob or "long" in blob
    assert "simple" in blob or "not for" in blob
    assert "10.0.0" not in blob


def test_no_phrase_matching_in_follow_up_or_fallback(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._run_llm_and_tts).lower()
    for phrase in ("go to sleep", "nap time", "goodnight", "what time"):
        assert phrase not in src


def test_note_own_speech_from_wav(tmp_path):
    import wave
    import numpy as np
    clip = tmp_path / "g.wav"
    rate, seconds = 16000, 0.5
    with wave.open(str(clip), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(
            (np.zeros(int(rate * seconds), dtype=np.int16)).tobytes()
        )
    barge_signal.reset_for_tests()
    barge_signal.note_own_speech_wav(clip)
    assert barge_signal.own_speech_playing()
    barge_signal.reset_for_tests()


def test_note_own_speech_wav_zero_rate_uses_fallback(monkeypatch):
    import wave

    class _Wf:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def getframerate(self):
            return 0

        def getnframes(self):
            return 100

    monkeypatch.setattr(wave, "open", lambda *a, **k: _Wf())
    barge_signal.reset_for_tests()
    barge_signal.note_own_speech_wav("clip.wav")
    assert barge_signal.own_speech_playing()
    barge_signal.clear_own_speech()
    assert barge_signal.own_speech_playing() is False
    barge_signal.reset_for_tests()


def test_follow_up_uses_a_fresh_chunker(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._run_llm_and_tts)
    assert "SentenceChunker()" in src
    assert src.count("SentenceChunker()") >= 2

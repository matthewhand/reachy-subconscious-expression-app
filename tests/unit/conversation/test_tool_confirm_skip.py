"""Skip the second LLM round after simple confirm tools (TDD)."""
from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool
from reachy_subconscious_expression_app.conscious.conv_settings_tool import (
    SetIdleSleepTimeTool,
    SetVolumePreferenceTool,
)
from reachy_subconscious_expression_app.conversation import tool_confirm as tc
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
def lp(monkeypatch, tmp_path):
    _stub_modules(monkeypatch)
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    cmt.defer_mode_writes(False)


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


class _FakeLLM:
    def __init__(self, lines, status_code=200):
        self.status_code = status_code
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return b"nope"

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


def _tool_only_stream(name: str, arguments: str, call_id: str = "call_1"):
    return [
        _sse({"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments},
        }]}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        "data: [DONE]",
    ]


def _content_stream(text: str):
    return [
        _sse({"choices": [{"delta": {"content": text}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]


class _Rec:
    def __init__(self, streams):
        self.is_closed = False
        self.payloads: list[dict] = []
        self._streams = list(streams)

    def stream(self, method, url, **kwargs):
        if "chat/completions" in str(url):
            self.payloads.append(kwargs.get("json") or {})
            return _FakeLLM(self._streams.pop(0) if self._streams else [])
        return _FakeTTS()


def _install(tool):
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != tool.name]
        + [tool.spec()]
    )
    return core, saved


def test_simple_tools_are_named_not_phrase_matched():
    assert "set_volume_preference" in tc.SIMPLE_CONFIRM_TOOLS
    assert "audio_control" in tc.SIMPLE_CONFIRM_TOOLS
    assert "set_idle_sleep_time" in tc.SIMPLE_CONFIRM_TOOLS
    assert "go_to_sleep" in tc.SIMPLE_CONFIRM_TOOLS
    assert "silence" in tc.SIMPLE_CONFIRM_TOOLS
    assert "set_mode" in tc.SIMPLE_CONFIRM_TOOLS
    assert "report_settings" not in tc.SIMPLE_CONFIRM_TOOLS
    assert "lookup_tool" not in tc.SIMPLE_CONFIRM_TOOLS
    assert "camera" not in tc.SIMPLE_CONFIRM_TOOLS
    assert tc.effective_name({
        "name": "run_tool",
        "arguments": '{"name":"set_volume_preference","args":{"percent":20}}',
    }) == "set_volume_preference"
    assert tc.needs_followup([{
        "name": "run_tool",
        "arguments": '{"name":"camera"}',
    }]) is True
    assert tc.confirmation_for(
        [{"name": "set_volume_preference"}],
        ['{"ok":true,"volume_pct":25,"say":"Okay, my volume is 25 percent."}'],
    ) == "Okay, my volume is 25 percent."
    assert tc.confirmation_for(
        [{"name": "audio_control"}],
        ['{"ok":true,"volume_pct":40}'],
    ) == "Okay, volume is 40 percent."
    assert tc.confirmation_for(
        [{"name": "report_settings"}],
        ['{"ok":true,"say":"lots of settings"}'],
    ) is None
    assert tc.confirmation_for(
        [{"name": "set_mode"}],
        ['{"ok":true}'],
    ) == tc.DEFAULT_LINE
    assert tc.confirmation_for(
        [{"name": "set_mode"}],
        ['{"ok":true,"mode":"statue_rest"}'],
    ) == tc.DEFAULT_LINE
    assert tc.confirmation_for(
        [{"name": "set_mode"}],
        ['{"ok":true,"mode":"sleep"}'],
    ) == tc.SLEEP_LINE
    assert tc.confirmation_for(
        [{"name": "go_to_sleep"}],
        ['{"ok":true}'],
    ) == tc.SLEEP_LINE


# Same leaked-markup sample recover_run_tool_call already handles (#173).
_LEAKED_AUDIO = 'audio_control</parameter><parameter=args>{"volume_delta": -5}'


def test_garbled_run_tool_name_uses_recovered_catalog_name():
    """Skip decision must see audio_control after bonsai leaks tag markup."""
    call = {
        "name": "run_tool",
        "arguments": json.dumps({"name": _LEAKED_AUDIO, "args": {}}),
    }
    name, args = tc.recovered_name_args(call)
    assert name == "audio_control"
    assert args == {"volume_delta": -5}
    assert tc.effective_name(call) == "audio_control"
    assert tc.needs_followup([call]) is False
    assert tc.confirmation_for(
        [call],
        ['{"ok":true,"volume_pct":45}'],
    ) == "Okay, volume is 45 percent."
    native = {"name": _LEAKED_AUDIO, "arguments": "{}"}
    n2, a2 = tc.recovered_name_args(native)
    assert n2 == "audio_control"
    assert a2 == {"volume_delta": -5}
    assert tc.needs_followup([native]) is False
    assert tc.needs_followup([{
        "name": "run_tool",
        "arguments": json.dumps({
            "name": 'camera</parameter><parameter=args>{"n":1}',
            "args": {},
        }),
    }]) is True


def test_recover_non_dict_args_keeps_original_pair(monkeypatch):
    def _bad(name, args):
        return "audio_control", None

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conscious.conv_tool_index.recover_run_tool_call",
        _bad,
    )
    name, args = tc.recovered_name_args({
        "name": _LEAKED_AUDIO, "arguments": "{}",
    })
    assert name == _LEAKED_AUDIO
    assert args == {}
    assert tc.needs_followup([{
        "name": _LEAKED_AUDIO, "arguments": "{}",
    }]) is True


@pytest.mark.asyncio
async def test_volume_tool_skips_followup_and_speaks_say(lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    from reachy_subconscious_expression_app.core import user_settings as us
    us._cache["key"] = None
    us._cache["data"] = {}
    core, saved = _install(SetVolumePreferenceTool(apply=lambda pct: None))
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "volume 25"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)

        h._stream_tts_sentence = capture
        rec = _Rec([_tool_only_stream(
            "set_volume_preference", '{"percent":25}',
        )])
        h._http_client = rec
        await h._run_llm_and_tts("volume 25")
        assert len(rec.payloads) == 1, rec.payloads
        assert any("25" in s and "volume" in s.lower() for s in spoken), spoken
        assert h.conversation_history[-1]["role"] == "assistant"
        assert "25" in h.conversation_history[-1]["content"]
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        us._cache["key"] = None
        us._cache["data"] = {}


@pytest.mark.asyncio
async def test_run_tool_volume_also_skips_followup(lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    from reachy_subconscious_expression_app.core import user_settings as us
    us._cache["key"] = None
    us._cache["data"] = {}
    core, saved = _install(SetVolumePreferenceTool(apply=lambda pct: None))
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "quieter"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)

        h._stream_tts_sentence = capture
        rec = _Rec([_tool_only_stream(
            "run_tool",
            '{"name":"set_volume_preference","args":{"percent":15}}',
        )])
        h._http_client = rec
        await h._run_llm_and_tts("quieter")
        assert len(rec.payloads) == 1
        assert any("15" in s for s in spoken), spoken
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        us._cache["key"] = None
        us._cache["data"] = {}


@pytest.mark.asyncio
async def test_garbled_run_tool_audio_control_skips_followup(lp):
    class _Audio:
        name = "audio_control"

        def spec(self):
            return {
                "type": "function", "name": self.name,
                "description": "Volume",
                "parameters": {
                    "type": "object",
                    "properties": {"volume_delta": {"type": "integer"}},
                },
            }

        def __call__(self, deps=None, **kw):
            return {"ok": True, "volume_pct": 45,
                    "say": "Okay, volume is 45 percent."}

    core, saved = _install(_Audio())
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "quieter"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)

        h._stream_tts_sentence = capture
        rec = _Rec([_tool_only_stream(
            "run_tool",
            json.dumps({"name": _LEAKED_AUDIO, "args": {}}),
        )])
        h._http_client = rec
        await h._run_llm_and_tts("quieter")
        assert len(rec.payloads) == 1, rec.payloads
        assert any("45" in s and "volume" in s.lower() for s in spoken), spoken
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_set_mode_speaks_say_then_flushes_without_followup(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")
    core, saved = _install(SetModeTool())
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)
            h._note_tts_queued(int(0.2 * 16000), 16000)

        h._stream_tts_sentence = capture
        rec = _Rec([_tool_only_stream(
            "set_mode", '{"mode":"sleep"}', "call_sleep",
        )])
        h._http_client = rec
        await h._run_llm_and_tts("please rest")
        assert len(rec.payloads) == 1
        assert any("sleep" in s.lower() for s in spoken), spoken
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert got and got[0][0] == live_contracts.VERB_SLEEP
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


@pytest.mark.asyncio
async def test_idle_sleep_tool_skips_followup(lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    from reachy_subconscious_expression_app.core import user_settings as us
    us._cache["key"] = None
    us._cache["data"] = {}
    core, saved = _install(SetIdleSleepTimeTool())
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "idle five minutes"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)

        h._stream_tts_sentence = capture
        rec = _Rec([_tool_only_stream(
            "set_idle_sleep_time", '{"minutes":5}',
        )])
        h._http_client = rec
        await h._run_llm_and_tts("idle five minutes")
        assert len(rec.payloads) == 1
        assert any("sleep" in s.lower() for s in spoken), spoken
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        us._cache["key"] = None
        us._cache["data"] = {}


@pytest.mark.asyncio
async def test_report_settings_still_does_followup(lp):
    class _Report:
        name = "report_settings"

        def spec(self):
            return {
                "type": "function", "name": self.name,
                "description": "Read settings",
                "parameters": {"type": "object", "properties": {}},
            }

        def __call__(self, deps=None, **kw):
            return {"ok": True, "volume_pct": 40,
                    "say": "Volume 40, sleep after five minutes."}

    core, saved = _install(_Report())
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "what are your settings"}]
        spoken: list[str] = []

        async def capture(sentence, gen=None):
            spoken.append(sentence)

        h._stream_tts_sentence = capture
        rec = _Rec([
            _tool_only_stream("report_settings", "{}"),
            _content_stream("Volume is 40 percent."),
        ])
        h._http_client = rec
        await h._run_llm_and_tts("what are your settings")
        assert len(rec.payloads) >= 2
        assert rec.payloads[1].get("tool_choice") == "none"
        assert any("40" in s for s in spoken), spoken
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_pipeline_has_no_transcript_phrase_matching(lp):
    import inspect
    src = inspect.getsource(lp.LocalPipelineHandler._run_llm_and_tts).lower()
    for phrase in ("go to sleep", "nap time", "goodnight", "turn it down"):
        assert phrase not in src

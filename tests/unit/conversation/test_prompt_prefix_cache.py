"""LAN/device chat prefix must stay byte-stable across consecutive turns.

LM Studio / llama.cpp reuse a cached prompt prefix only when tools + the
system message are identical. Volatile context (clock, pending
notifications, per-turn counters) belongs on the last user message.
"""
from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_tool_index as cti
from reachy_subconscious_expression_app.conversation import prompt_prefix as pp
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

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
    prompts = types.ModuleType("reachy_mini_conversation_app.prompts")
    prompts.get_session_instructions = lambda: (
        "You are Reachy, a friendly robot assistant."
    )
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
        ("reachy_mini_conversation_app.prompts", prompts),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp(monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_TOOL_INDEX", raising=False)
    monkeypatch.delenv("REACHY_HOT_TOOLS", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    us._cache["data"] = {}


def _core():
    import reachy_mini_conversation_app.tools.core_tools as core
    if not hasattr(core, "ALL_TOOLS"):
        core.ALL_TOOLS = {}
    if not hasattr(core, "ALL_TOOL_SPECS"):
        core.ALL_TOOL_SPECS = []
    return core


class _Probe:
    def __init__(self, name):
        self.name = name
        self.description = f"{name} help."
        self.parameters_schema = {
            "type": "object",
            "properties": {"percent": {"type": "integer"}},
            "required": [],
        }

    def spec(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }


def _install_catalog():
    core = _core()
    saved = (dict(core.ALL_TOOLS), list(core.ALL_TOOL_SPECS))
    names = (
        "go_to_sleep", "silence", "set_volume_preference", "set_mode",
        "camera", "audio_control", "set_idle_sleep_time",
    )
    probes = {name: _Probe(name) for name in names}
    core.ALL_TOOLS = {**core.ALL_TOOLS, **probes}
    core.ALL_TOOL_SPECS = (
        [s for s in core.ALL_TOOL_SPECS if s.get("name") not in probes]
        + [p.spec() for p in probes.values()]
    )
    return core, saved


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )


def _prefix(payload: dict) -> dict:
    return pp.cacheable_prefix(payload)


def test_split_moves_clock_and_pending_notes_out_of_system():
    pending = (
        "\n## Pending notifications (signaled silently while you were away)\n"
        "\n- [medium] Dinner: ready\n"
        "\nLead with the most relevant of these — naturally, "
        "in the user's first turn.\n"
    )
    raw = (
        "You are Reachy.\n"
        "Current time is 2026-10-24T07:43:00Z.\n"
        f"{pending}"
        "## TOOL INDEX\nset_mode() - rest\n"
    )
    stable, volatile = pp.split_stable_and_volatile(raw)
    assert "Current time" not in stable
    assert "2026-10-24T07:43:00Z" not in stable
    assert "Pending notifications" not in stable
    assert "Dinner" not in stable
    assert "## TOOL INDEX" in stable
    assert "set_mode() - rest" in stable
    assert "You are Reachy." in stable
    assert "2026-10-24T07:43:00Z" in volatile
    assert "Dinner" in volatile


def test_attach_volatile_copies_last_user_and_leaves_history_alone():
    history = [{"role": "user", "content": "hello"}]
    messages = [{"role": "system", "content": "sys"}, dict(history[0])]
    out = pp.attach_volatile_to_last_user(messages, "now: 07:43")
    assert out[-1]["content"].startswith("hello")
    assert "now: 07:43" in out[-1]["content"]
    assert history[0]["content"] == "hello"
    assert messages[1]["content"] == "hello"


def test_attach_volatile_does_not_invent_a_user_turn():
    messages = [{"role": "system", "content": "sys"}]
    out = pp.attach_volatile_to_last_user(messages, "now: 07:43")
    assert [m["role"] for m in out] == ["system"]
    assert out[0]["content"] == "sys"


@pytest.mark.parametrize("dest", ("lan", "device"))
def test_prefix_identical_across_two_consecutive_turns(lp, monkeypatch, dest):
    if dest == "device":
        monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8091/v1")
        monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    else:
        monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope(dest)
    core, saved = _install_catalog()
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "hello there"}]
        first = h._llm_request_payload("hello there", destination=dest)
        h.conversation_history = [
            {"role": "user", "content": "hello there"},
            {"role": "assistant", "content": "Hi."},
            {"role": "user", "content": "set volume to 30"},
        ]
        second = h._llm_request_payload("set volume to 30", destination=dest)
        assert _prefix(first) == _prefix(second)
        assert json.dumps(_prefix(first), sort_keys=True) == json.dumps(
            _prefix(second), sort_keys=True)
        assert "tools" in second, "payload has no tools — catalog install failed"
        keys = list(second)
        assert keys.index("tools") < keys.index("messages")
        assert first["messages"][0]["role"] == "system"
        blob = json.dumps(_prefix(first))
        assert "10.0." not in blob
        assert ("ubuntu" + "-" + "max") not in blob
        assert ("/" + "home" + "/" + "pollen") not in blob
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_lan_volatile_clock_moves_to_last_user(lp, monkeypatch):
    ticks = {"n": 0}

    def _ticking():
        ticks["n"] += 1
        return (
            "You are Reachy, a friendly robot assistant.\n"
            f"Current time is 2026-10-24T07:4{ticks['n']}:00Z.\n"
        )

    import reachy_mini_conversation_app.prompts as prompts
    monkeypatch.setattr(prompts, "get_session_instructions", _ticking)

    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    core, saved = _install_catalog()
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "hi"}]
        first = h._llm_request_payload("hi", destination="lan")
        h.conversation_history = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "Hey."},
            {"role": "user", "content": "louder"},
        ]
        second = h._llm_request_payload("louder", destination="lan")
        assert _prefix(first) == _prefix(second)
        sys_text = first["messages"][0]["content"]
        assert "Current time" not in sys_text
        assert "2026-10-24T07:4" not in sys_text
        users = [m for m in second["messages"] if m["role"] == "user"]
        assert "2026-10-24T07:4" in users[-1]["content"]
        assert users[-1]["content"].startswith("louder")
        assert h.conversation_history[-1]["content"] == "louder"
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_lan_tools_order_does_not_break_prefix(lp, monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    core, saved = _install_catalog()
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "hi"}]
        first = h._llm_request_payload("hi", destination="lan")
        core.ALL_TOOL_SPECS = list(reversed(list(core.ALL_TOOL_SPECS)))
        h.conversation_history.append({"role": "assistant", "content": "Hey."})
        h.conversation_history.append({"role": "user", "content": "again"})
        second = h._llm_request_payload("again", destination="lan")
        assert _prefix(first) == _prefix(second)
        assert cti.compact_tool_index(core.ALL_TOOL_SPECS) == (
            cti.compact_tool_index(list(reversed(core.ALL_TOOL_SPECS)))
        )
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved

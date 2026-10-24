"""Local-pipeline advertisement of the hybrid tool index (TDD)."""

from __future__ import annotations

import importlib
import json
import logging
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_tool_index as cti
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
    monkeypatch.delenv("REACHY_TOOL_INDEX", raising=False)
    monkeypatch.delenv("REACHY_HOT_TOOLS", raising=False)
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    ps.reset_unavailable_notice()


def _core():
    import reachy_mini_conversation_app.tools.core_tools as core
    if not hasattr(core, "ALL_TOOLS"):
        core.ALL_TOOLS = {}
    if not hasattr(core, "ALL_TOOL_SPECS"):
        core.ALL_TOOL_SPECS = []
    return core


class _Probe:
    def __init__(self, name, result=None):
        self.name = name
        self.calls = []
        self._result = result if result is not None else {"ok": True, "name": name}
        self.description = (
            f"{name.replace('_', ' ').capitalize()} help essay. "
            "Confirm the change to the user aloud in one short sentence."
        )
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "percent": {"type": "integer"},
                "reason": {"type": "string"},
            },
            "required": [],
        }

    def spec(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps=None, **kwargs):
        self.calls.append(dict(kwargs))
        return self._result


def _install_catalog(names=None):
    core = _core()
    saved = (dict(core.ALL_TOOLS), list(core.ALL_TOOL_SPECS))
    names = names or (
        "go_to_sleep", "silence", "set_volume_preference", "set_mode",
        "get_mode", "camera", "audio_control", "enter_guard",
        "unlock_sleep", "set_idle_rest_time", "report_settings",
        "sleep_quiet", "query_user_guide", "describe_current_expression",
        "delegate_to_agent", "desk_ping",
    )
    probes = {}
    specs = []
    for name in names:
        probe = _Probe(name)
        probes[name] = probe
        specs.append(probe.spec())
    core.ALL_TOOLS = {**core.ALL_TOOLS, **probes}
    core.ALL_TOOL_SPECS = (
        [s for s in core.ALL_TOOL_SPECS if s.get("name") not in probes]
        + specs
    )
    return core, saved, probes


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps="pipeline-deps",
        llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
    )


def test_lan_payload_uses_hot_native_tools_and_index(lp, monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://litellm.example:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        payload = h._llm_request_payload("hello", destination="lan")
        names = [t["function"]["name"] for t in payload.get("tools") or []]
        assert "go_to_sleep" in names
        assert "silence" in names
        assert "set_volume_preference" in names
        assert "run_tool" in names
        assert "lookup_tool" in names
        assert "set_mode" not in names
        assert "enter_guard" not in names
        sys_msg = next(m["content"] for m in payload["messages"] if m["role"] == "system")
        assert "set_mode(" in sys_msg
        assert "enter_guard(" in sys_msg
        assert sys_msg == h._llm_request_payload("hello", destination="lan")["messages"][0]["content"]
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_flag_off_keeps_full_native_tools(lp, monkeypatch):
    monkeypatch.setenv("REACHY_TOOL_INDEX", "0")
    ps.set_scope("lan")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        payload = h._llm_request_payload("hello", destination="lan")
        names = [t["function"]["name"] for t in payload.get("tools") or []]
        assert "set_mode" in names
        assert "enter_guard" in names
        assert "run_tool" not in names
        sys_msg = next(m["content"] for m in payload["messages"] if m["role"] == "system")
        assert "set_mode(" not in sys_msg
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_cloud_default_keeps_full_native_tools(lp):
    ps.set_scope("cloud")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        payload = h._llm_request_payload("hello", destination="cloud")
        names = [t["function"]["name"] for t in payload.get("tools") or []]
        assert "set_mode" in names
        assert "run_tool" not in names
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_device_scope_keeps_existing_small_tool_list(lp, monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8091/v1")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.setenv("REACHY_TOOL_INDEX", "1")
    ps.set_scope("device")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        payload = h._llm_request_payload("hello", destination="device")
        names = {t["function"]["name"] for t in payload.get("tools") or []}
        assert names <= {"go_to_sleep", "set_volume_preference"}
        assert "run_tool" not in names
        sys_msg = next(m["content"] for m in payload["messages"] if m["role"] == "system")
        assert "enter_guard(" not in sys_msg
        assert ps.approx_tokens(sys_msg) < 150
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_pipeline_run_tool_dispatches_and_validates(lp):
    ps.set_scope("lan")
    core, saved, probes = _install_catalog()
    try:
        h = _handler(lp)
        ok = await h._dispatch_registry_tool(
            "run_tool",
            json.dumps({"name": "silence", "args": {"reason": "hush"}}),
        )
        body = json.loads(ok)
        assert body.get("ok") is True
        assert probes["silence"].calls == [{"reason": "hush"}]

        bad = await h._dispatch_registry_tool(
            "run_tool",
            json.dumps({"name": "set_volume_preference", "args": {"percent": "loud"}}),
        )
        err = json.loads(bad)
        assert err.get("ok") is False
        assert err.get("schema") or err.get("parameters")
        assert probes["set_volume_preference"].calls == []
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_pipeline_lookup_tool(lp):
    ps.set_scope("lan")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        raw = await h._dispatch_registry_tool(
            "lookup_tool", json.dumps({"name": "set_mode"}),
        )
        body = json.loads(raw)
        assert body.get("ok") is True
        assert "set_mode" in json.dumps(body)
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_pipeline_run_tool_respects_device_allow_list(lp, monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_TOOLS", "go_to_sleep,set_volume_preference")
    ps.set_scope("device")
    core, saved, probes = _install_catalog()
    try:
        h = _handler(lp)
        raw = await h._dispatch_registry_tool(
            "run_tool",
            json.dumps({"name": "enter_guard", "args": {}}),
        )
        body = json.loads(raw)
        assert body.get("ok") is False
        assert probes["enter_guard"].calls == []
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_payload_logs_prompt_budget(lp, caplog):
    ps.set_scope("lan")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        with caplog.at_level(logging.INFO):
            h._llm_request_payload("hello", destination="lan")
        text = caplog.text
        assert "spec_bytes" in text or "prompt" in text.lower()
        assert "token" in text.lower()
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


@pytest.mark.asyncio
async def test_run_tool_error_does_not_fall_through_ungated(lp, monkeypatch):
    """A hybrid dispatch crash must not reach the ungated ALL_TOOLS path."""
    ps.set_scope("lan")
    core, saved, probes = _install_catalog()

    class _Ungated:
        def __init__(self):
            self.calls = []

        async def __call__(self, deps=None, **kwargs):
            self.calls.append(dict(kwargs))
            return {"ok": True, "bypassed": True}

    ungated = _Ungated()
    core.ALL_TOOLS = {**core.ALL_TOOLS, "run_tool": ungated}

    async def boom(*_a, **_k):
        raise RuntimeError("dispatch exploded")

    monkeypatch.setattr(cti, "dispatch_run_tool", boom)
    try:
        h = _handler(lp)
        raw = await h._dispatch_registry_tool(
            "run_tool",
            json.dumps({"name": "enter_guard", "args": {}}),
        )
        body = json.loads(raw)
        assert body.get("ok") is False
        assert "bypassed" not in body
        assert ungated.calls == []
        assert probes["enter_guard"].calls == []
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_lan_prompt_has_routing_cues_for_idle_sleep(lp, monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://litellm.example:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    core, saved, _probes = _install_catalog((
        "go_to_sleep", "silence", "set_volume_preference",
        "set_idle_sleep_time", "set_mode", "enter_guard",
    ))
    try:
        h = _handler(lp)
        payload = h._llm_request_payload(
            "Set your idle sleep time to 5 minutes", destination="lan",
        )
        tools = payload.get("tools") or []
        names = [t["function"]["name"] for t in tools]
        assert names[0] == "run_tool"
        assert "set_idle_sleep_time" not in names
        vol = next(t for t in tools if t["function"]["name"] == "set_volume_preference")
        vol_desc = vol["function"]["description"]
        assert "ONLY" in vol_desc
        assert "loudness" in vol_desc.lower() or "volume" in vol_desc.lower()
        sys_msg = next(m["content"] for m in payload["messages"] if m["role"] == "system")
        low = sys_msg.lower()
        assert "not available directly" in low
        assert "run_tool" in sys_msg
        assert "set_idle_sleep_time" in sys_msg
        assert "### settings" in sys_msg
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


def test_lan_hybrid_prompt_is_smaller_than_full_catalog(lp, monkeypatch):
    ps.set_scope("lan")
    core, saved, _probes = _install_catalog()
    try:
        h = _handler(lp)
        hybrid = h._llm_request_payload("hello", destination="lan")
        monkeypatch.setenv("REACHY_TOOL_INDEX", "0")
        full = h._llm_request_payload("hello", destination="lan")
        hybrid_tools = json.dumps(hybrid.get("tools") or [], separators=(",", ":"))
        full_tools = json.dumps(full.get("tools") or [], separators=(",", ":"))
        hybrid_sys = next(m["content"] for m in hybrid["messages"] if m["role"] == "system")
        assert len(hybrid_tools) < len(full_tools)
        assert len(hybrid_tools) + len(hybrid_sys) < len(full_tools) * 2
        assert len(hybrid.get("tools") or []) < len(full.get("tools") or [])
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved

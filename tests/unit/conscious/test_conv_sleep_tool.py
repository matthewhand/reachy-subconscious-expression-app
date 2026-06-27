"""Contract tests for M81 — give the conv model a ``go_to_sleep`` tool.

The conv realtime model can't end a conversation on its own (sleep/wake is the
guardian's job). M81 injects one extra tool into conv's registry for a folded
session: ``go_to_sleep``, whose handler writes the guardian's ``sleep`` verb to
the shared control channel. ``install_sleep_tool`` / ``remove_sleep_tool``
add/restore exactly the two registry globals, mirroring M79's strip/restore.

We stub a fake ``core_tools`` module so the test doesn't need the conv app.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_sleep_tool
from reachy_subconscious_expression_app.conscious.conv_sleep_tool import (
    GoToSleepTool,
    SLEEP_TOOL_NAME,
)


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "do_nothing": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "do_nothing"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


# ---- tool behaviour ------------------------------------------------------


def test_tool_call_invokes_sleep_signal_and_reports_sleeping():
    calls = []
    tool = GoToSleepTool(sleep_signal=lambda reason: calls.append(reason) or True)
    out = asyncio.run(tool(None, reason="user said goodbye"))
    assert calls == ["user said goodbye"]
    assert out["status"] == "sleeping"


def test_tool_call_defaults_reason_when_absent():
    seen = {}
    tool = GoToSleepTool(sleep_signal=lambda reason: seen.setdefault("r", reason) or True)
    asyncio.run(tool(None))
    assert seen["r"]  # non-empty default reason


def test_tool_call_reports_error_when_signal_returns_false():
    tool = GoToSleepTool(sleep_signal=lambda reason: False)
    out = asyncio.run(tool(None))
    assert out["status"] == "error"


def test_tool_call_reports_error_when_signal_raises():
    def _boom(reason):
        raise RuntimeError("no channel")

    tool = GoToSleepTool(sleep_signal=_boom)
    out = asyncio.run(tool(None))
    assert out["status"] == "error"


def test_spec_shape_matches_conv_function_spec():
    spec = GoToSleepTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == SLEEP_TOOL_NAME
    assert "parameters" in spec and spec["parameters"]["type"] == "object"


# ---- install / remove ----------------------------------------------------


def test_install_adds_tool_to_both_globals(fake_core):
    token = conv_sleep_tool.install_sleep_tool()
    assert token is not None
    assert SLEEP_TOOL_NAME in fake_core.ALL_TOOLS
    spec_names = {s["name"] for s in fake_core.ALL_TOOL_SPECS}
    assert SLEEP_TOOL_NAME in spec_names
    # pre-existing tools untouched
    assert "camera" in fake_core.ALL_TOOLS
    assert "do_nothing" in fake_core.ALL_TOOLS


def test_remove_restores_both_globals(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_sleep_tool.install_sleep_tool()
    conv_sleep_tool.remove_sleep_tool(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_does_not_duplicate_spec_on_double_install(fake_core):
    t1 = conv_sleep_tool.install_sleep_tool()
    conv_sleep_tool.install_sleep_tool()  # second install over the first
    names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert names.count(SLEEP_TOOL_NAME) == 1
    # restoring the first token yields the original registry (no sleep tool).
    conv_sleep_tool.remove_sleep_tool(t1)
    assert SLEEP_TOOL_NAME not in fake_core.ALL_TOOLS


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert conv_sleep_tool.install_sleep_tool() is None


def test_remove_with_none_token_leaves_registry_untouched(fake_core):
    """remove(None) — nothing was installed — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    conv_sleep_tool.remove_sleep_tool(None)
    assert fake_core.ALL_TOOLS == before


def test_installed_tool_is_dispatchable(fake_core):
    """The instance placed in ALL_TOOLS is awaitable like conv expects."""
    calls = []
    tool = GoToSleepTool(sleep_signal=lambda r: calls.append(r) or True)
    conv_sleep_tool.install_sleep_tool(tool)
    looked_up = fake_core.ALL_TOOLS[SLEEP_TOOL_NAME]
    out = asyncio.run(looked_up(None, reason="bye"))
    assert out["status"] == "sleeping"
    assert calls == ["bye"]

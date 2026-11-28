"""install/remove seam for the conv tool registry (same pattern as camera/sleep tools)."""

from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_rover_tool as C
from reachy_subconscious_expression_app.rover import gate as G
from reachy_subconscious_expression_app.rover import tools as T

from .test_rover_tools_268 import FakeLink


@pytest.fixture
def fake_core(monkeypatch):
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "do_nothing": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "do_nothing"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools.core_tools", core)
    monkeypatch.delenv("REACHY_ROVER_DISABLE", raising=False)
    return core


@pytest.fixture
def box(tmp_path):
    return T.RoverToolbox(link=FakeLink(), gate=G.MotionGate(tmp_path / "g.json"))


def test_install_registers_all_five_tools_and_specs(fake_core, box):
    token = C.install_rover_tools(box)
    assert token is not None
    for n in ("rover_status", "rover_battery", "rover_imu", "rover_drive", "rover_stop"):
        assert n in fake_core.ALL_TOOLS
        assert any(s["name"] == n for s in fake_core.ALL_TOOL_SPECS)
    assert "camera" in fake_core.ALL_TOOLS


def test_remove_restores_registry_and_shuts_the_toolbox_down(fake_core, box):
    box._gate.arm(seconds=60, moves=2)
    token = C.install_rover_tools(box)
    C.remove_rover_tools(token)
    assert set(fake_core.ALL_TOOLS) == {"camera", "do_nothing"}
    assert [s["name"] for s in fake_core.ALL_TOOL_SPECS] == ["camera", "do_nothing"]
    assert ("stop",) in box._link.calls and box._link.closed
    assert box._gate.status().armed is False


def test_remove_with_none_is_safe(fake_core):
    C.remove_rover_tools(None)


def test_remove_stops_wheels_even_if_registry_restore_fails(fake_core, box, monkeypatch):
    token = C.install_rover_tools(box)
    monkeypatch.delitem(sys.modules, "reachy_mini_conversation_app.tools.core_tools")
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", None)
    C.remove_rover_tools(token)
    assert ("stop",) in box._link.calls


def test_install_skipped_when_disabled(fake_core, box, monkeypatch):
    monkeypatch.setenv("REACHY_ROVER_DISABLE", "1")
    assert C.install_rover_tools(box) is None
    assert "rover_drive" not in fake_core.ALL_TOOLS


def test_install_without_conv_app_is_non_fatal(monkeypatch, box):
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", None)
    monkeypatch.delenv("REACHY_ROVER_DISABLE", raising=False)
    assert C.install_rover_tools(box) is None


def test_conv_manager_wires_install_and_remove():
    import inspect
    from reachy_subconscious_expression_app.conscious import conv_manager
    src = inspect.getsource(conv_manager)
    assert "install_rover_tools()" in src and "remove_rover_tools(" in src
    # removal happens in the finally block, before the registry restore
    assert src.index("remove_rover_tools(") < src.index("restore_motion_tools(getattr")

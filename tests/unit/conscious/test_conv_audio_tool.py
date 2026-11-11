"""Tests for conv_audio_tool (Issue #16): volume & SFX control for conversation."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.conscious import conv_audio_tool
from reachy_subconscious_expression_app.conscious.conv_audio_tool import (
    AUDIO_TOOL_NAME,
    AudioControlTool,
    install_audio_tool,
    remove_audio_tool,
)
from reachy_subconscious_expression_app.expression import animation_audio as aa


class _FakeVolume:
    """In-memory VolumeController stand-in for volume testing."""

    def __init__(self, pct: int = 60) -> None:
        self.pct = pct
        self.sets: list[int] = []

    def current_percent(self) -> int:
        return self.pct

    def set_percent(self, p: int) -> bool:
        p = max(0, min(100, int(p)))
        self.pct = p
        self.sets.append(p)
        return True


@pytest.fixture(autouse=True)
def _isolate_audio(tmp_path, monkeypatch):
    """Isolate animation-audio policy file and invalidate caches."""
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    aa.invalidate_sound_cache()
    yield
    aa.invalidate_policy_cache()
    aa.invalidate_sound_cache()


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "silence": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "silence"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


# ---- tool spec -----------------------------------------------------------


def test_tool_spec_shape():
    tool = AudioControlTool()
    spec = tool.spec()
    assert spec["type"] == "function"
    assert spec["name"] == AUDIO_TOOL_NAME
    props = spec["parameters"]["properties"]
    assert "volume" in props
    assert "volume_delta" in props
    assert "sfx_enabled" in props
    assert spec["parameters"]["required"] == []


# ---- volume set ----------------------------------------------------------


def test_volume_set_exact():
    vol = _FakeVolume(50)
    tool = AudioControlTool(volume_controller=vol)

    res = asyncio.run(tool(volume=75))
    assert res["ok"] is True
    assert res["volume_pct"] == 75
    assert vol.pct == 75
    assert vol.sets == [75]


def test_volume_set_clamps():
    vol = _FakeVolume(50)
    tool = AudioControlTool(volume_controller=vol)

    # Upper clamp
    res_high = asyncio.run(tool(volume=150))
    assert res_high["ok"] is True
    assert res_high["volume_pct"] == 100
    assert vol.pct == 100

    # Lower clamp
    res_low = asyncio.run(tool(volume=-20))
    assert res_low["ok"] is True
    assert res_low["volume_pct"] == 0
    assert vol.pct == 0


# ---- volume delta --------------------------------------------------------


def test_volume_delta_positive_and_negative():
    vol = _FakeVolume(50)
    tool = AudioControlTool(volume_controller=vol)

    # Increase by 15 -> 65
    res1 = asyncio.run(tool(volume_delta=15))
    assert res1["ok"] is True
    assert res1["volume_pct"] == 65
    assert vol.pct == 65

    # Decrease by 20 -> 45
    res2 = asyncio.run(tool(volume_delta=-20))
    assert res2["ok"] is True
    assert res2["volume_pct"] == 45
    assert vol.pct == 45


def test_volume_delta_clamps():
    vol = _FakeVolume(80)
    tool = AudioControlTool(volume_controller=vol)

    # Delta exceeding 100 clamps to 100
    res_high = asyncio.run(tool(volume_delta=50))
    assert res_high["ok"] is True
    assert res_high["volume_pct"] == 100
    assert vol.pct == 100

    # Delta exceeding 0 clamps to 0
    res_low = asyncio.run(tool(volume_delta=-150))
    assert res_low["ok"] is True
    assert res_low["volume_pct"] == 0
    assert vol.pct == 0


# ---- SFX toggle ----------------------------------------------------------


def test_sfx_toggle_enables_and_disables():
    vol = _FakeVolume(70)
    tool = AudioControlTool(volume_controller=vol)

    # Enable SFX
    res_on = asyncio.run(tool(sfx_enabled=True))
    assert res_on["ok"] is True
    assert res_on["sfx_enabled"] is True
    assert aa.sound_enabled() is True
    assert vol.pct == 70  # volume preserved

    # Disable SFX
    res_off = asyncio.run(tool(sfx_enabled=False))
    assert res_off["ok"] is True
    assert res_off["sfx_enabled"] is False
    assert aa.sound_enabled() is False
    assert vol.pct == 70  # volume preserved! NOT zeroed
    assert aa.pre_silent_volume() is None  # no latch


# ---- query ---------------------------------------------------------------


def test_query_returns_current_state_without_mutations():
    vol = _FakeVolume(42)
    aa.set_sound_enabled(True, volume_ctl=vol, mute_volume=False)
    tool = AudioControlTool(volume_controller=vol)

    # Clear sets to verify query performs no mutation
    vol.sets.clear()

    res = asyncio.run(tool())
    assert res["ok"] is True
    assert res["volume_pct"] == 42
    assert res["sfx_enabled"] is True
    assert vol.sets == []  # No volume set called


def test_combined_volume_and_sfx_call():
    vol = _FakeVolume(30)
    tool = AudioControlTool(volume_controller=vol)

    res = asyncio.run(tool(volume=85, sfx_enabled=False))
    assert res["ok"] is True
    assert res["volume_pct"] == 85
    assert res["sfx_enabled"] is False
    assert vol.pct == 85
    assert aa.sound_enabled() is False


# ---- install / remove ----------------------------------------------------


def test_install_adds_tool_to_core(fake_core):
    vol = _FakeVolume(60)
    token = install_audio_tool(volume_controller=vol)
    assert token is not None
    assert AUDIO_TOOL_NAME in fake_core.ALL_TOOLS
    spec_names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert AUDIO_TOOL_NAME in spec_names


def test_remove_restores_core_globals(fake_core):
    orig_tools = dict(fake_core.ALL_TOOLS)
    orig_specs = list(fake_core.ALL_TOOL_SPECS)
    token = install_audio_tool()
    assert token is not None
    remove_audio_tool(token)
    assert fake_core.ALL_TOOLS == orig_tools
    assert fake_core.ALL_TOOL_SPECS == orig_specs


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert install_audio_tool() is None


def test_remove_none_is_safe_noop(fake_core):
    orig_tools = dict(fake_core.ALL_TOOLS)
    orig_specs = list(fake_core.ALL_TOOL_SPECS)
    remove_audio_tool(None)
    assert fake_core.ALL_TOOLS == orig_tools
    assert fake_core.ALL_TOOL_SPECS == orig_specs

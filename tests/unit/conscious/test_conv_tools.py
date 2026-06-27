"""Contract tests for M79 — strip conv's body-motion tools.

The conv realtime model advertises tools from ``core_tools.ALL_TOOL_SPECS`` and
dispatches them via ``core_tools.ALL_TOOLS``. M79 removes the body-motion tools
from both for the duration of a folded conv session so the subconscious's
transcript chooser (M78) is the sole driver of conversational body language.

We stub a fake ``core_tools`` module so the test doesn't depend on the conv app
being installed, then assert strip/restore mutate exactly those two globals.
"""

from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_tools


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {
        "play_emotion": object(),
        "dance": object(),
        "stop_dance": object(),
        "stop_emotion": object(),
        "move_head": object(),
        "head_tracking": object(),
        "do_nothing": object(),
        "camera": object(),
    }
    core.ALL_TOOL_SPECS = [{"name": n} for n in core.ALL_TOOLS]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


def test_strip_removes_motion_tools_from_both_globals(fake_core):
    token = conv_tools.strip_motion_tools()
    assert token is not None
    remaining = set(fake_core.ALL_TOOLS)
    # All six motion tools gone...
    assert remaining == {"do_nothing", "camera"}
    # ...and gone from the advertised specs too.
    spec_names = {s["name"] for s in fake_core.ALL_TOOL_SPECS}
    assert spec_names == {"do_nothing", "camera"}


def test_restore_puts_everything_back(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_tools.strip_motion_tools()
    conv_tools.restore_motion_tools(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_non_motion_tools_are_preserved(fake_core):
    conv_tools.strip_motion_tools()
    assert "do_nothing" in fake_core.ALL_TOOLS
    assert "camera" in fake_core.ALL_TOOLS


def test_strip_returns_none_when_conv_absent(monkeypatch):
    """If conv isn't importable, strip is a graceful no-op returning None."""
    # Ensure the module is absent and import raises.
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    token = conv_tools.strip_motion_tools()
    assert token is None


def test_restore_with_none_token_leaves_registry_untouched(fake_core):
    """restore(None) — nothing was stripped — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    conv_tools.restore_motion_tools(None)
    assert fake_core.ALL_TOOLS == before


def test_strip_is_idempotent_then_restore(fake_core):
    """A second strip over the already-stripped registry still restores to the
    first-strip baseline cleanly (each call returns its own token)."""
    token1 = conv_tools.strip_motion_tools()
    token2 = conv_tools.strip_motion_tools()  # no motion tools left now
    # restoring token2 yields the once-stripped registry...
    conv_tools.restore_motion_tools(token2)
    assert set(fake_core.ALL_TOOLS) == {"do_nothing", "camera"}
    # ...and restoring token1 yields the full original.
    conv_tools.restore_motion_tools(token1)
    assert "play_emotion" in fake_core.ALL_TOOLS


def test_custom_name_set(fake_core):
    """An explicit name set strips only those, leaving the rest."""
    conv_tools.strip_motion_tools(frozenset({"dance"}))
    assert "dance" not in fake_core.ALL_TOOLS
    assert "play_emotion" in fake_core.ALL_TOOLS  # not in the custom set

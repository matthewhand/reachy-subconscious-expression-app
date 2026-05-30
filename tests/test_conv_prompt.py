"""Contract tests for M80 — strip movement/expression lines from conv's prompt.

M79 stripped the conv model's body-motion tools; M80 strips the now-stale
movement guidance from its session prompt so the model neither narrates nor
attempts gestures it can no longer perform. ``conv_prompt`` wraps conv's
``prompts.get_session_instructions`` for the duration of a folded conv session
and rebinds the symbol on the already-imported realtime handlers (which import
it by name at module top), restoring everything on teardown.

We stub fake ``prompts`` / handler modules so the test doesn't depend on the
conv app being installed.
"""

from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_prompt


_RAW = (
    "## TOOL & MOVEMENT RULES\n"
    "Use tools only when helpful and summarize results briefly.\n"
    "Use the camera for real visuals only — never invent details.\n"
    "The head can move (left/right/up/down/front).\n"
    "\n"
    "Enable head tracking when looking at a person; disable otherwise.\n"
)


def test_filter_drops_movement_lines_and_appends_override():
    out = conv_prompt.filter_instructions(_RAW)
    assert "the head can move" not in out.lower()
    assert "head tracking" not in out.lower()
    # camera line (a kept tool) survives
    assert "camera" in out
    # authoritative override appended
    assert "animated automatically" in out.lower()
    assert "## BODY & MOVEMENT" in out


def test_filter_is_idempotent_on_movement_removal():
    once = conv_prompt.filter_instructions(_RAW)
    # No movement markers remain to drop a second time (override clause has none).
    assert "the head can move" not in once.lower()
    twice = conv_prompt.filter_instructions(once)
    assert "the head can move" not in twice.lower()


@pytest.fixture
def fake_conv(monkeypatch):
    """Install fake prompts + two handler modules binding the function by name."""
    prompts = types.ModuleType("reachy_mini_conversation_app.prompts")

    def _original() -> str:
        return _RAW

    prompts.get_session_instructions = _original

    openai_mod = types.ModuleType("reachy_mini_conversation_app.openai_realtime")
    openai_mod.get_session_instructions = _original  # imported-by-name binding
    gemini_mod = types.ModuleType("reachy_mini_conversation_app.gemini_live")
    gemini_mod.get_session_instructions = _original

    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.prompts", prompts)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.openai_realtime", openai_mod
    )
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.gemini_live", gemini_mod
    )
    return prompts, openai_mod, gemini_mod, _original


def test_install_wraps_prompts_and_rebinds_handlers(fake_conv):
    prompts, openai_mod, gemini_mod, original = fake_conv
    token = conv_prompt.install_prompt_filter()
    assert token is not None
    # All three now produce filtered output.
    for mod in (prompts, openai_mod, gemini_mod):
        out = mod.get_session_instructions()
        assert "the head can move" not in out.lower()
        assert "animated automatically" in out.lower()
    # And none still point at the original.
    assert prompts.get_session_instructions is not original


def test_remove_restores_everything(fake_conv):
    prompts, openai_mod, gemini_mod, original = fake_conv
    token = conv_prompt.install_prompt_filter()
    conv_prompt.remove_prompt_filter(token)
    assert prompts.get_session_instructions is original
    assert openai_mod.get_session_instructions is original
    assert gemini_mod.get_session_instructions is original
    assert prompts.get_session_instructions() == _RAW


def test_install_returns_none_when_prompts_absent(monkeypatch):
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.prompts", None)
    assert conv_prompt.install_prompt_filter() is None


def test_remove_is_safe_with_none():
    conv_prompt.remove_prompt_filter(None)  # must not raise


def test_handler_not_rebound_if_it_holds_a_different_ref(fake_conv):
    """A handler that doesn't share the original ref is left untouched."""
    prompts, openai_mod, gemini_mod, original = fake_conv

    def _other() -> str:
        return "custom"

    openai_mod.get_session_instructions = _other
    token = conv_prompt.install_prompt_filter()
    # openai handler kept its own function (not the shared original).
    assert openai_mod.get_session_instructions is _other
    # gemini (still the original) got wrapped.
    assert gemini_mod.get_session_instructions is not original
    conv_prompt.remove_prompt_filter(token)
    # restore leaves the divergent handler as-is.
    assert openai_mod.get_session_instructions is _other

"""Listening master switch — default ON, persistent on/off file, fail-safe."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import listening


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "listening-before-chat")


def test_default_on_when_missing():
    assert listening.enabled() is True


def test_set_roundtrip():
    listening.set_enabled(False)
    assert listening.enabled() is False
    assert listening.LISTENING_FILE.read_text().strip() == "off"
    listening.set_enabled(True)
    assert listening.enabled() is True
    assert listening.LISTENING_FILE.read_text().strip() == "on"


@pytest.mark.parametrize("tok", ["off", "0", "false", "no", "OFF"])
def test_off_synonyms(tok):
    listening.LISTENING_FILE.write_text(tok)
    assert listening.enabled() is False


def test_garbage_defaults_on():
    """Fail-safe: anything that isn't an explicit off-token keeps listening."""
    listening.LISTENING_FILE.write_text("banana")
    assert listening.enabled() is True


def test_suspend_forces_off_and_restore_previous_on():
    listening.set_enabled(True)
    assert listening.held_by_conversation() is False
    assert listening.suspend_for_conversation() is True
    assert listening.enabled() is False
    assert listening.held_by_conversation() is True
    # second start is idempotent and keeps the original previous flag
    assert listening.suspend_for_conversation() is False
    assert listening.enabled() is False
    assert listening.restore_after_conversation() is True
    assert listening.enabled() is True
    assert listening.held_by_conversation() is False


def test_suspend_restore_previous_off():
    listening.set_enabled(False)
    listening.suspend_for_conversation()
    assert listening.enabled() is False
    listening.restore_after_conversation()
    assert listening.enabled() is False


def test_restore_without_suspend_is_noop():
    listening.set_enabled(True)
    assert listening.restore_after_conversation() is False
    assert listening.enabled() is True

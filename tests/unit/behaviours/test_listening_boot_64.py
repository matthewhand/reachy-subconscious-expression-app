"""Issue #64 — wake words are armed by default at every boot; only an explicit
voice command keeps them off across a reboot."""
from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import listening


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "listening-before-chat")


def test_stale_dashboard_off_is_reset_at_boot():
    listening.set_enabled(False)                    # old dashboard toggle
    assert listening.enabled() is False
    assert listening.reset_on_boot() is True
    assert listening.enabled() is True
    assert listening.LISTENING_FILE.read_text().strip() == "on"


def test_voice_owned_off_survives_boot():
    listening.set_enabled(False, source="voice")
    assert listening.LISTENING_FILE.read_text().strip() == "off:voice"
    assert listening.enabled() is False
    assert listening.voice_owned_off() is True
    assert listening.reset_on_boot() is False
    assert listening.enabled() is False


def test_boot_reset_noop_when_already_on_or_missing():
    assert listening.reset_on_boot() is False
    listening.set_enabled(True)
    assert listening.reset_on_boot() is False
    assert listening.enabled() is True


def test_setting_on_clears_voice_ownership():
    listening.set_enabled(False, source="voice")
    listening.set_enabled(True)
    assert listening.voice_owned_off() is False
    assert listening.enabled() is True


def test_chat_hold_round_trip_keeps_voice_ownership():
    listening.set_enabled(False, source="voice")
    assert listening.suspend_for_conversation() is True
    assert listening.restore_after_conversation() is True
    assert listening.voice_owned_off() is True


def test_chat_hold_round_trip_plain_on():
    listening.set_enabled(True)
    listening.suspend_for_conversation()
    assert listening.enabled() is False
    listening.restore_after_conversation()
    assert listening.enabled() is True

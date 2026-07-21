"""Dual-audio status builder for Live chrome / Overview."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.webui import audio_status
from reachy_subconscious_expression_app.expression import animation_audio as aa
from reachy_subconscious_expression_app.tts import gate as tts_gate


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    # Avoid has_sound map cost; status must not call catalog()
    monkeypatch.setattr(
        aa, "counts_summary",
        lambda **k: {
            "with_sound": 84, "silent": 21, "sound_disabled": 0, "total": 105,
        },
    )


def test_build_audio_status_tts_off_default():
    st = audio_status.build_audio_status()
    assert st["announce_tts_enabled"] is False
    assert "announce: off" in st["announce_tts_label"].lower()
    assert st["animation_pick_filter"] == "all"
    assert st["animation_pick_label"].startswith("sfx:")
    assert st["animation_counts"]["total"] == 105
    assert "announce:" in st["summary"] and "sfx:" in st["summary"]
    # Three-layer model for Sound-at-a-glance UX
    assert set(st["layers"]) >= {"conversation", "announce", "animation"}
    assert st["layers"]["announce"]["state"] == "off"
    assert st["layers"]["conversation"]["state"] == "realtime"


def test_build_audio_status_reflects_toggles(tmp_path, monkeypatch):
    tts_gate.set_enabled(True)
    aa.set_sound_enabled(True)  # master defaults off
    aa.set_pick_filter("silent")
    st = audio_status.build_audio_status()
    assert st["announce_tts_enabled"] is True
    assert "announce: on" in st["announce_tts_label"].lower()
    assert st["animation_pick_filter"] == "silent"
    assert "sfx: silent" in st["animation_pick_label"]
    assert st["layers"]["announce"]["state"] == "on"
    assert st["layers"]["animation"]["state"] == "silent"
    assert st["animation_sound_enabled"] is True


def test_build_audio_status_master_sfx_off():
    # Default is already off; set pick filter then confirm chip ignores it.
    assert aa.sound_enabled() is False
    aa.set_pick_filter("sound")  # ignored on chip when master off
    st = audio_status.build_audio_status()
    assert st["animation_sound_enabled"] is False
    assert st["animation_pick_label"] == "sfx: off"
    assert st["layers"]["animation"]["state"] == "off"
    assert st["layers"]["animation"]["enabled"] is False
    # Cold default: master off without ALSA latch is not "mute all"
    assert st["speakers_muted"] is False
    assert st["pre_silent_volume"] is None
    assert st["layers"]["animation"]["speakers_muted"] is False


def test_build_audio_status_mute_all_latch(monkeypatch):
    """Mute-all path: master off + pre_silent_volume latch → distinct label."""
    assert aa.sound_enabled() is False
    monkeypatch.setattr(aa, "pre_silent_volume", lambda: 72)
    st = audio_status.build_audio_status()
    assert st["animation_sound_enabled"] is False
    assert st["speakers_muted"] is True
    assert st["pre_silent_volume"] == 72
    assert st["animation_pick_label"] == "sfx: mute all (vol 0%)"
    assert st["layers"]["animation"]["state"] == "mute_all"
    assert st["layers"]["animation"]["speakers_muted"] is True

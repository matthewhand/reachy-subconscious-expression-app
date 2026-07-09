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
    # Avoid full catalog load cost
    monkeypatch.setattr(
        aa, "catalog",
        lambda **k: {
            "pick_filter": aa.pick_filter(),
            "counts": {"with_sound": 84, "silent": 21, "sound_disabled": 0, "total": 105},
            "with_sound": [], "silent": [],
        },
    )


def test_build_audio_status_tts_off_default():
    st = audio_status.build_audio_status()
    assert st["announce_tts_enabled"] is False
    assert "off" in st["announce_tts_label"].lower()
    assert st["animation_pick_filter"] == "all"
    assert "anim:" in st["animation_pick_label"]
    assert st["animation_counts"]["total"] == 105
    assert "tts" in st["summary"]


def test_build_audio_status_reflects_toggles(tmp_path, monkeypatch):
    tts_gate.set_enabled(True)
    aa.set_pick_filter("silent")
    st = audio_status.build_audio_status()
    assert st["announce_tts_enabled"] is True
    assert "on" in st["announce_tts_label"].lower()
    assert st["animation_pick_filter"] == "silent"
    assert "silent" in st["animation_pick_label"]

"""Animation-audio policy: grouping, toggles, filters, play_sound_for gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.expression import animation_audio as aa
from reachy_subconscious_expression_app.expression.primitives import (
    Primitive,
    PrimitiveRegistry,
)


class _FakeVolume:
    """In-memory VolumeController stand-in for master-gate volume latch tests."""

    def __init__(self, pct: int = 80) -> None:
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
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    aa.invalidate_sound_cache()
    # Inject a tiny live-like registry: emotions with/without sound + a dance.
    dances = {
        "yeah_nod": Primitive("dance", "yeah_nod", "nod", 1.0),
    }
    emotions = {
        "laughing1": Primitive("emotion", "laughing1", "laugh", 1.0),
        "waiting": Primitive("emotion", "waiting", "wait", 1.0),
        "yes1": Primitive("emotion", "yes1", "yes", 1.0),
    }
    reg = PrimitiveRegistry(dances=dances, emotions=emotions)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.expression.primitives.default_registry",
        lambda: reg,
    )
    # has_sound: mock detection — laughing1/yes1 with sound, waiting/yeah_nod silent
    def _det(name, kind=None):
        return name in ("laughing1", "yes1")

    monkeypatch.setattr(aa, "detect_has_sound", _det)
    # Default fake volume so set_sound_enabled never shells out to amixer.
    fake_vol = _FakeVolume(80)
    monkeypatch.setattr(aa, "_default_volume_controller", lambda: fake_vol)
    aa.invalidate_sound_cache()
    yield
    aa.invalidate_policy_cache()
    aa.invalidate_sound_cache()


def test_grouping_with_sound_vs_silent():
    cat = aa.catalog(refresh_has_sound=True)
    with_names = {e["name"] for e in cat["with_sound"]}
    silent_names = {e["name"] for e in cat["silent"]}
    assert "laughing1" in with_names
    assert "yes1" in with_names
    assert "waiting" in silent_names
    assert "yeah_nod" in silent_names
    assert cat["counts"]["with_sound"] == 2
    assert cat["counts"]["silent"] == 2
    # Directional: with-sound group is emotions that have sidecars; dances silent
    assert all(e["kind"] == "emotion" for e in cat["with_sound"])


def test_counts_summary_matches_catalog_without_entry_lists():
    aa.invalidate_sound_cache()
    summary = aa.counts_summary(refresh=True)
    cat = aa.catalog()
    assert summary == cat["counts"]
    assert summary["total"] == 4
    assert summary["with_sound"] == 2


def test_toggle_persists_and_play_sound_for():
    # Master ships OFF — turn on so per-move allow is testable.
    aa.set_sound_enabled(True)
    assert aa.play_sound_for("laughing1") is True  # master on + default allowed
    aa.set_sound_allowed("laughing1", False)
    aa.invalidate_policy_cache()
    assert aa.sound_allowed("laughing1") is False
    assert aa.play_sound_for("laughing1") is False
    # Silent primitive never "plays sound"
    assert aa.play_sound_for("waiting") is False
    assert aa.play_sound_for("yeah_nod") is False
    # Re-enable
    aa.set_sound_allowed("laughing1", True)
    assert aa.play_sound_for("laughing1") is True
    # File on disk
    assert aa.POLICY_FILE.exists()
    text = aa.POLICY_FILE.read_text()
    assert "disabled_sound" in text


def test_master_gate_defaults_off_and_mutes_all_sidecars():
    """Default enabled=false → play_sound_for always False; prefs preserved."""
    assert aa.sound_enabled() is False
    aa.set_sound_allowed("laughing1", True)
    assert aa.play_sound_for("laughing1") is False  # master still off

    aa.set_sound_enabled(True)
    aa.invalidate_policy_cache()
    assert aa.sound_enabled() is True
    assert aa.play_sound_for("laughing1") is True

    aa.set_sound_enabled(False)
    aa.invalidate_policy_cache()
    assert aa.sound_enabled() is False
    assert aa.play_sound_for("laughing1") is False
    assert aa.play_sound_for("yes1") is False
    # Per-name allow still stored for when master returns
    assert aa.sound_allowed("laughing1") is True
    cat = aa.catalog()
    assert cat["enabled"] is False
    laugh = next(e for e in cat["with_sound"] if e["name"] == "laughing1")
    assert laugh["sound_allowed"] is True
    assert laugh["plays_sound"] is False

    aa.set_sound_enabled(True)
    assert aa.play_sound_for("laughing1") is True
    text = aa.POLICY_FILE.read_text()
    assert '"enabled"' in text


def test_master_silent_zeros_volume_and_restores_on_enable():
    """Completely silent = sidecars off + volume 0%; re-enable restores level."""
    vol = _FakeVolume(72)
    info_on = aa.set_sound_enabled(True, volume_ctl=vol)
    assert info_on["enabled"] is True
    assert vol.pct == 72  # enable with no prior latch leaves level alone

    info_off = aa.set_sound_enabled(False, volume_ctl=vol)
    assert info_off["enabled"] is False
    assert info_off["volume_pct"] == 0
    assert info_off["pre_silent_volume"] == 72
    assert vol.pct == 0
    assert aa.pre_silent_volume() == 72
    assert aa.play_sound_for("laughing1") is False

    # Re-assert silent keeps latched previous, re-zeros
    vol.pct = 5  # something else raised volume; silent re-asserts 0
    info_off2 = aa.set_sound_enabled(False, volume_ctl=vol)
    assert vol.pct == 0
    assert info_off2["pre_silent_volume"] == 72  # latch not overwritten

    info_restore = aa.set_sound_enabled(True, volume_ctl=vol)
    assert info_restore["enabled"] is True
    assert info_restore.get("volume_restored") is True
    assert info_restore["volume_pct"] == 72
    assert vol.pct == 72
    assert aa.pre_silent_volume() is None
    assert aa.play_sound_for("laughing1") is True


def test_set_sound_enabled_without_muting_volume():
    """When mute_volume=False, toggling SFX preserves ALSA volume and pre_silent latch."""
    vol = _FakeVolume(65)
    # Enable SFX first
    info_on = aa.set_sound_enabled(True, volume_ctl=vol, mute_volume=False)
    assert info_on["enabled"] is True
    assert aa.sound_enabled() is True
    assert vol.pct == 65
    assert vol.sets == []

    # Disable SFX with mute_volume=False
    info_off = aa.set_sound_enabled(False, volume_ctl=vol, mute_volume=False)
    assert info_off["enabled"] is False
    assert aa.sound_enabled() is False
    assert vol.pct == 65  # volume must NOT be zeroed
    assert aa.pre_silent_volume() is None  # latch must NOT be set
    assert vol.sets == []  # ctl.set_percent was not called

    # Re-enable SFX with mute_volume=False
    info_on2 = aa.set_sound_enabled(True, volume_ctl=vol, mute_volume=False)
    assert info_on2["enabled"] is True
    assert aa.sound_enabled() is True
    assert vol.pct == 65
    assert vol.sets == []


def test_set_sound_enabled_without_muting_volume_preserves_existing_latch():
    """Toggling with mute_volume=False leaves any pre-existing pre_silent_volume untouched."""
    vol = _FakeVolume(50)
    # Mute all (mute_volume=True)
    aa.set_sound_enabled(False, volume_ctl=vol, mute_volume=True)
    assert aa.pre_silent_volume() == 50
    assert vol.pct == 0

    # Toggle with mute_volume=False
    aa.set_sound_enabled(True, volume_ctl=vol, mute_volume=False)
    assert aa.sound_enabled() is True
    # Volume was not restored by mute_volume=False
    assert vol.pct == 0
    # Latch is preserved
    assert aa.pre_silent_volume() == 50

    aa.set_sound_enabled(False, volume_ctl=vol, mute_volume=False)
    assert aa.sound_enabled() is False
    assert vol.pct == 0
    assert aa.pre_silent_volume() == 50



def test_filter_silent_excludes_enabled_with_sound():
    aa.set_sound_enabled(True)
    aa.set_sound_allowed("laughing1", True)
    aa.set_sound_allowed("yes1", True)
    names = ["laughing1", "waiting", "yeah_nod", "yes1"]
    silent = aa.filter_names(names, "silent")
    assert "laughing1" not in silent
    assert "yes1" not in silent
    assert "waiting" in silent
    assert "yeah_nod" in silent
    # Disable laughing1 → becomes silent-when-played
    aa.set_sound_allowed("laughing1", False)
    silent2 = aa.filter_names(names, "silent")
    assert "laughing1" in silent2
    sound_only = aa.filter_names(names, "sound")
    assert sound_only == ["yes1"]
    # Master off → every name is silent-when-played; sound pool empty
    aa.set_sound_allowed("laughing1", True)
    aa.set_sound_enabled(False)
    assert aa.filter_names(names, "sound") == []
    assert set(aa.filter_names(names, "silent")) == set(names)


def test_pick_filter_persists():
    assert aa.pick_filter() == "all"
    aa.set_pick_filter("silent")
    aa.invalidate_policy_cache()
    assert aa.pick_filter() == "silent"
    with pytest.raises(ValueError):
        aa.set_pick_filter("loud")


def test_play_sound_for_mutes_during_chat(monkeypatch):
    aa.set_sound_enabled(True)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.core.live_contracts.read_guardian_state",
        lambda path=None: {"state": "LISTENING", "guard_mode_engaged": False},
    )
    assert aa.play_sound_for("laughing1") is False
    assert aa.play_sound_for("laughing1", context="guard_detect") is True


def test_play_sound_for_allows_active_idle(monkeypatch):
    aa.set_sound_enabled(True)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.core.live_contracts.read_guardian_state",
        lambda path=None: {"state": "IDLE", "guard_mode_engaged": False},
    )
    assert aa.play_sound_for("laughing1") is True


def test_play_sound_for_mutes_sleep_and_guard_unless_detect(monkeypatch):
    aa.set_sound_enabled(True)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.core.live_contracts.read_guardian_state",
        lambda path=None: {"state": "SLEEPING", "guard_mode_engaged": False},
    )
    assert aa.play_sound_for("laughing1") is False
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.core.live_contracts.read_guardian_state",
        lambda path=None: {"state": "IDLE", "guard_mode_engaged": True},
    )
    assert aa.play_sound_for("laughing1") is False
    assert aa.play_sound_for("laughing1", context="guard_detect") is True


def test_play_move_gate_honors_sound_off(monkeypatch, tmp_path):
    """Shipped motion_executor path passes sound= to play_move and diaries it."""
    from reachy_subconscious_expression_app.subconscious import motion_executor as me
    from reachy_subconscious_expression_app.core.schema import MotionDesire
    from reachy_subconscious_expression_app.behaviours import activity_diary as diary

    aa.set_sound_allowed("laughing1", False)
    monkeypatch.setenv(diary.DIARY_FILE_ENV, str(tmp_path / "diary.jsonl"))

    calls = []

    class FakeReachy:
        def play_move(self, move, sound=True):
            calls.append({"move": move, "sound": sound})

    monkeypatch.setattr(me, "build_move", lambda name, kind: f"MOVE:{name}")
    monkeypatch.setattr(me, "_notify_watchdog_if_attached", lambda r: None)
    monkeypatch.setattr(me, "_safe_write", lambda *a, **k: None)
    monkeypatch.setattr(me, "_wait_for_quiet_before_announce", lambda *a, **k: None)
    monkeypatch.setattr(me, "_tts_master_on", lambda: False)

    # Minimal desire that plays one emotion stage
    desire = MotionDesire(
        source="ambient",
        intent="amused",
        primitives=["laughing1"],
        intensity=0.5,
    )
    reg = PrimitiveRegistry(
        dances={},
        emotions={
            "laughing1": Primitive("emotion", "laughing1", "laugh", 0.1),
        },
    )
    me.execute_desire(desire, FakeReachy(), reg)
    assert calls, "play_move should have been called"
    assert calls[0]["sound"] is False
    entries = diary.read_activities()["entries"]
    assert entries
    assert entries[0]["sound_played"] is False

    # Re-enable master + per-move → sound True
    calls.clear()
    aa.set_sound_enabled(True)
    aa.set_sound_allowed("laughing1", True)
    me.execute_desire(desire, FakeReachy(), reg)
    assert calls[0]["sound"] is True
    assert diary.read_activities()["entries"][0]["sound_played"] is True

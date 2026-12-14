"""Issue #123 — quiet hours persist, night-cap raises, morning restore never 0.

TDD: these fail until night_volume.cap_raise / day_restore_percent exist and
restore_full + the morning tick honour them. No amixer, no robot, no real clock.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.audio.volume import VolumeController
from reachy_subconscious_expression_app.core import user_settings


class FakeVolume:
    def __init__(self, current=80, set_ok=True):
        self.current = current
        self.set_ok = set_ok
        self.sets = []

    def current_percent(self):
        return self.current

    def set_percent(self, p):
        self.sets.append(int(p))
        if self.set_ok:
            self.current = int(p)
        return self.set_ok


class FakeRunner:
    def __init__(self):
        self.levels = []

    def __call__(self, argv):
        from types import SimpleNamespace
        self.levels.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="[100%]", stderr="")


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_master_muted",
        staticmethod(lambda: False),
    )
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "1")


def at(hhmm: str) -> datetime:
    h, m = hhmm.split(":")
    return datetime(2026, 10, 21, int(h), int(m))


def _sset_pcts(runner: FakeRunner) -> list[int]:
    out = []
    for argv in runner.levels:
        if len(argv) >= 4 and argv[1] == "sset":
            token = argv[3]
            if token.endswith("%"):
                out.append(int(token[:-1]))
    return out


# --------------------------------------------------------------------------
# Window edges + overnight wrap (single source of truth)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("hhmm,start,end,inside", [
    ("20:00", "20:00", "08:00", True),   # start inclusive
    ("07:59", "20:00", "08:00", True),
    ("08:00", "20:00", "08:00", False),  # end exclusive
    ("19:59", "20:00", "08:00", False),
    ("00:00", "20:00", "08:00", True),
    ("12:00", "20:00", "08:00", False),
    ("22:00", "22:00", "07:00", True),
    ("07:00", "22:00", "07:00", False),
    ("01:00", "01:00", "05:00", True),
    ("05:00", "01:00", "05:00", False),
])
def test_is_night_edges_and_overnight_wrap(hhmm, start, end, inside):
    h, m = hhmm.split(":")
    assert nv.is_night(int(h) * 60 + int(m), start, end) is inside


def test_set_config_omitting_volume_pct_keeps_existing_level():
    nv.set_config(enabled=True, start="22:00", end="07:00", volume_pct=7)
    nv.set_config(start="20:00", end="08:00")  # Schedule Apply shape
    cfg = nv.config()
    assert cfg["start"] == "20:00" and cfg["end"] == "08:00"
    assert cfg["volume_pct"] == 7


# --------------------------------------------------------------------------
# cap_raise — every restore_full / wake / chat raise
# --------------------------------------------------------------------------


def test_cap_raise_inside_overnight_window():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    assert nv.cap_raise(100, now=at("23:30")) == 15
    assert nv.cap_raise(40, now=at("03:00")) == 15
    assert nv.cap_raise(10, now=at("20:00")) == 10  # already under the cap


def test_cap_raise_outside_window_unchanged():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    assert nv.cap_raise(100, now=at("12:00")) == 100
    assert nv.cap_raise(55, now=at("08:00")) == 55  # end exclusive


def test_cap_raise_disabled_is_passthrough():
    nv.set_config(enabled=False, start="20:00", end="08:00", volume_pct=1)
    assert nv.cap_raise(100, now=at("23:00")) == 100


def test_restore_full_capped_at_night_volume(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    user_settings.set_value("volume_pct", 80)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.audio.night_volume.status",
        lambda now=None: {
            "enabled": True, "phase": "night", "volume_pct": 15,
            "start": "20:00", "end": "08:00",
        },
    )
    runner = FakeRunner()
    assert VolumeController(runner=runner).restore_full() is True
    assert 15 in _sset_pcts(runner)
    assert 80 not in _sset_pcts(runner)
    assert 100 not in _sset_pcts(runner)


def test_restore_full_uncapped_in_day(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    user_settings.set_value("volume_pct", 80)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.audio.night_volume.status",
        lambda now=None: {
            "enabled": True, "phase": "day", "volume_pct": 15,
            "start": "20:00", "end": "08:00",
        },
    )
    runner = FakeRunner()
    VolumeController(runner=runner).restore_full()
    assert 80 in _sset_pcts(runner)


# --------------------------------------------------------------------------
# Morning un-dim never restores to 0
# --------------------------------------------------------------------------


def test_day_restore_percent_zero_or_missing_uses_day_default():
    user_settings.set_value("volume_pct", 62)
    assert nv.day_restore_percent(0) == 62
    assert nv.day_restore_percent(None) == 62
    assert nv.day_restore_percent("garbage") == 62
    assert nv.day_restore_percent(80) == 80


def test_day_restore_percent_falls_back_to_100_when_pref_missing():
    user_settings.clear("volume_pct")
    assert nv.day_restore_percent(0) == 100
    assert nv.day_restore_percent(None) == 100


def test_morning_tick_never_restores_zero():
    user_settings.clear("volume_pct")
    nv._write_state_file({
        "enabled": True, "start": "22:00", "end": "07:00",
        "volume_pct": 20, "applied_phase": "night", "pre_night_volume": 0,
    })
    sched = nv.NightVolumeScheduler(controller=FakeVolume(current=20))
    assert sched.tick(at("07:00")) == "restored"
    assert sched.controller.sets[-1] != 0
    assert sched.controller.sets[-1] == 100


def test_morning_tick_uses_user_day_pref_when_pre_night_was_zero():
    user_settings.set_value("volume_pct", 55)
    nv._write_state_file({
        "enabled": True, "start": "22:00", "end": "07:00",
        "volume_pct": 20, "applied_phase": "night", "pre_night_volume": 0,
    })
    vol = FakeVolume(current=20)
    sched = nv.NightVolumeScheduler(controller=vol)
    assert sched.tick(at("08:00")) == "restored"
    assert vol.sets == [55]


def test_chat_reassert_does_not_force_100_percent():
    """Wake/chat re-assert must go through the night cap, not a raw 100."""
    from pathlib import Path
    src = (
        Path(__file__).resolve().parents[3]
        / "reachy_subconscious_expression_app"
        / "guardian"
        / "subconscious_supervisor.py"
    ).read_text(encoding="utf-8")
    chunk = src.split("def _chat_volume_reassert")[1].split(
        "def _chat_volume_restore")[0]
    assert "set_percent(100)" not in chunk
    assert "raise_target_percent" in chunk or "restore_full" in chunk

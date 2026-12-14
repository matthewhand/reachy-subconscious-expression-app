"""M58 — night-time volume mode: unit tests for the scheduler substrate
plus contract tests for the /night_volume routes.

Everything is injected/redirected: STATE_FILE goes to ``tmp_path``, env
overrides are cleared, and a FakeVolume stands in for the ALSA controller —
no amixer, no audio, no real clock (ticks take an explicit ``now``).
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import List, Optional

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.webui import server


# --------------------------------------------------------------------------
# Fakes / fixtures
# --------------------------------------------------------------------------


class FakeVolume:
    """Stands in for VolumeController: records set_percent calls."""

    def __init__(self, current: Optional[int] = 80, set_ok: bool = True) -> None:
        self.current = current
        self.set_ok = set_ok
        self.sets: List[int] = []

    def current_percent(self) -> Optional[int]:
        return self.current

    def set_percent(self, p: int) -> bool:
        self.sets.append(p)
        if self.set_ok:
            self.current = p
        return self.set_ok


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)
    # Default: no SFX mute-all latch so tick tests exercise real dim/restore.
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_master_muted",
        staticmethod(lambda: False),
    )


def at(hhmm: str) -> datetime:
    h, m = hhmm.split(":")
    return datetime(2026, 6, 10, int(h), int(m))


# --------------------------------------------------------------------------
# _parse_hhmm / is_night
# --------------------------------------------------------------------------


@pytest.mark.parametrize("text,expect", [
    ("00:00", 0), ("07:00", 420), ("22:00", 1320), ("23:59", 1439),
    (" 9:30 ", 570),
])
def test_parse_hhmm_valid(text, expect):
    assert nv._parse_hhmm(text) == expect


@pytest.mark.parametrize("text", ["", "7", "24:00", "12:60", "ab:cd", None, "12:00:00"])
def test_parse_hhmm_invalid(text):
    assert nv._parse_hhmm(text) is None


def test_is_night_wraps_midnight():
    # 22:00 → 07:00: inside after start, inside before end, outside midday.
    assert nv.is_night(23 * 60, "22:00", "07:00") is True
    assert nv.is_night(3 * 60, "22:00", "07:00") is True
    assert nv.is_night(12 * 60, "22:00", "07:00") is False
    # boundaries: [start, end)
    assert nv.is_night(22 * 60, "22:00", "07:00") is True
    assert nv.is_night(7 * 60, "22:00", "07:00") is False


def test_is_night_simple_window_and_degenerates():
    assert nv.is_night(2 * 60, "01:00", "05:00") is True
    assert nv.is_night(6 * 60, "01:00", "05:00") is False
    # start == end → never night; malformed → never night
    assert nv.is_night(120, "01:00", "01:00") is False
    assert nv.is_night(120, "nope", "05:00") is False


# --------------------------------------------------------------------------
# config() / set_config()
# --------------------------------------------------------------------------


def test_config_defaults():
    assert nv.config() == {"enabled": True, "start": "22:00",
                           "end": "07:00", "volume_pct": 20,
                           "quiet_notifications": False}


def test_config_env_overrides(monkeypatch):
    monkeypatch.setenv(nv.ENV_ENABLED, "0")
    monkeypatch.setenv(nv.ENV_START, "21:30")
    monkeypatch.setenv(nv.ENV_PCT, "35")
    cfg = nv.config()
    assert cfg["enabled"] is False
    assert cfg["start"] == "21:30" and cfg["volume_pct"] == 35


def test_config_file_beats_env(monkeypatch):
    monkeypatch.setenv(nv.ENV_PCT, "35")
    nv.set_config(volume_pct=50)
    assert nv.config()["volume_pct"] == 50


def test_config_malformed_file_times_fall_back():
    nv.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    nv.STATE_FILE.write_text(json.dumps({"start": "25:99", "volume_pct": "x"}))
    cfg = nv.config()
    assert cfg["start"] == nv.DEFAULT_START
    assert cfg["volume_pct"] == nv.DEFAULT_PCT


def test_set_config_merge_semantics():
    nv.set_config(volume_pct=30)
    nv.set_config(start="23:00")
    cfg = nv.config()
    assert cfg["volume_pct"] == 30 and cfg["start"] == "23:00"
    assert cfg["end"] == nv.DEFAULT_END  # untouched field keeps default


def test_set_config_rejects_bad_hhmm_and_clamps_pct():
    with pytest.raises(ValueError):
        nv.set_config(start="24:00")
    with pytest.raises(ValueError):
        nv.set_config(end="late")
    assert nv.set_config(volume_pct=250)["volume_pct"] == 100
    assert nv.set_config(volume_pct=-5)["volume_pct"] == 0


# --------------------------------------------------------------------------
# status()
# --------------------------------------------------------------------------


def test_status_phases():
    assert nv.status(at("23:30"))["phase"] == "night"
    assert nv.status(at("12:00"))["phase"] == "day"
    nv.set_config(enabled=False)
    assert nv.status(at("23:30"))["phase"] == "disabled"


def test_status_exposes_persisted_transition_fields():
    s = nv.status(at("12:00"))
    assert s["applied_phase"] is None and s["pre_night_volume"] is None


# --------------------------------------------------------------------------
# NightVolumeScheduler.tick()
# --------------------------------------------------------------------------


def make(current=80, set_ok=True):
    vol = FakeVolume(current=current, set_ok=set_ok)
    return nv.NightVolumeScheduler(controller=vol), vol


def test_tick_disabled():
    nv.set_config(enabled=False)
    sched, vol = make()
    assert sched.tick(at("23:00")) == "disabled"
    assert vol.sets == []


def test_tick_day_to_night_dims_and_stores_day_level():
    sched, vol = make(current=80)
    assert sched.tick(at("22:01")) == "dimmed"
    assert vol.sets == [20]
    state = json.loads(nv.STATE_FILE.read_text())
    assert state["applied_phase"] == "night"
    assert state["pre_night_volume"] == 80


def test_tick_skips_dim_when_sfx_mute_all_latched(monkeypatch):
    """Mute-all latches vol 0% — night must not raise speakers to night %."""
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_master_muted",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_latched_pct",
        staticmethod(lambda: 75),
    )
    sched, vol = make(current=0)
    assert sched.tick(at("22:01")) == "skipped-sfx-mute"
    assert vol.sets == []
    state = json.loads(nv.STATE_FILE.read_text())
    assert state["applied_phase"] == "night"
    # Must store true day level from SFX latch, not PCM 0%
    assert state["pre_night_volume"] == 75


def test_mute_then_night_does_not_poison_day_restore_after_unmute(monkeypatch):
    """day@80 mute → night skip → unmute must not restore pre_night=0."""
    latches = {"pct": 80}

    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_master_muted",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_latched_pct",
        staticmethod(lambda: latches["pct"]),
    )
    rewrites: list[int] = []
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_rewrite_sfx_latch",
        staticmethod(lambda p: rewrites.append(p) or True),
    )

    sched, vol = make(current=0)  # mute-all: PCM already 0
    assert sched.tick(at("22:01")) == "skipped-sfx-mute"
    assert vol.sets == []
    assert json.loads(nv.STATE_FILE.read_text())["pre_night_volume"] == 80

    # Still muted into day — rewrite latch to day level, do not set_percent(0)
    assert sched.tick(at("08:00")) == "skipped-sfx-mute"
    assert vol.sets == []
    assert rewrites == [80]
    assert json.loads(nv.STATE_FILE.read_text())["applied_phase"] == "day"


def test_dim_then_mute_then_day_rewrites_latch_to_day_not_night(monkeypatch):
    """dim to 20 → mute (latch 20) → day while muted → latch must become day 80."""
    # First: normal dim with SFX not muted
    sched, vol = make(current=80)
    assert sched.tick(at("22:01")) == "dimmed"
    assert vol.sets == [20]
    assert json.loads(nv.STATE_FILE.read_text())["pre_night_volume"] == 80

    # Now mute-all is latched at night % (20)
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_master_muted",
        staticmethod(lambda: True),
    )
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_latched_pct",
        staticmethod(lambda: 20),
    )
    rewrites: list[int] = []
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_rewrite_sfx_latch",
        staticmethod(lambda p: rewrites.append(p) or True),
    )
    vol.current = 0
    assert sched.tick(at("08:00")) == "skipped-sfx-mute"
    # Unmute will restore latch — must be day 80, not night 20
    assert rewrites == [80]
    assert vol.sets == [20]  # no extra set_percent during skip


def test_real_sfx_latch_path_day_night_day_via_animation_audio(tmp_path, monkeypatch):
    """Shipped path: mute-all + night_volume use real animation_audio latch APIs."""
    from reachy_subconscious_expression_app.expression import animation_audio as aa

    # Undefault autouse mute mock so real _sfx_master_muted runs
    monkeypatch.undo()
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()

    class V:
        def __init__(self):
            self.current = 80
            self.sets = []
        def current_percent(self):
            return self.current
        def set_percent(self, p):
            self.sets.append(p)
            self.current = p
            return True

    vol = V()
    # Mute-all: latch 80, snap 0 (use same Fake volume controller)
    info = aa.set_sound_enabled(False, volume_ctl=vol)
    assert info["volume_pct"] == 0
    assert aa.pre_silent_volume() == 80
    assert aa.sound_enabled() is False

    sched = nv.NightVolumeScheduler(controller=vol)
    # day→night while muted: pre_night from latch 80, no dim raise
    assert sched.tick(at("22:01")) == "skipped-sfx-mute"
    assert json.loads(nv.STATE_FILE.read_text())["pre_night_volume"] == 80
    assert vol.current == 0

    # night→day while still muted: rewrite latch to day 80
    assert sched.tick(at("08:00")) == "skipped-sfx-mute"
    assert aa.pre_silent_volume() == 80
    assert json.loads(nv.STATE_FILE.read_text())["applied_phase"] == "day"

    # unmute restores day level
    aa.set_sound_enabled(True, volume_ctl=vol)
    assert vol.current == 80


def test_tick_night_is_idempotent():
    sched, vol = make(current=80)
    sched.tick(at("22:01"))
    assert sched.tick(at("23:30")) == "noop"
    assert vol.sets == [20]  # no second dim


def test_tick_night_to_day_restores_stored_level():
    sched, vol = make(current=80)
    sched.tick(at("22:01"))
    assert sched.tick(at("07:00")) == "restored"
    assert vol.sets == [20, 80]
    assert json.loads(nv.STATE_FILE.read_text())["applied_phase"] == "day"


def test_tick_restore_falls_back_to_100():
    sched, vol = make()
    nv._write_state_file({"applied_phase": "night",
                          "pre_night_volume": "garbage"})
    assert sched.tick(at("12:00")) == "restored"
    assert vol.sets == [100]


def test_tick_dim_failure_retries_next_tick():
    sched, vol = make(current=80, set_ok=False)
    assert sched.tick(at("23:00")) == "dim-failed"
    assert nv._read_state_file().get("applied_phase") is None
    vol.set_ok = True
    assert sched.tick(at("23:01")) == "dimmed"


def test_tick_restart_mid_night_does_not_redim():
    # Process restarts at 02:00 with the transition already applied —
    # the persisted applied_phase must prevent a second dim (which would
    # clobber pre_night_volume with the already-dimmed level).
    nv._write_state_file({"applied_phase": "night", "pre_night_volume": 80,
                          "sleep_requested": True})
    sched, vol = make(current=20)
    assert sched.tick(at("02:00")) == "noop"
    assert vol.sets == []
    assert sched.tick(at("07:30")) == "restored"
    assert vol.sets == [80]


def test_tick_day_vol_equals_night_target_restores_correctly():
    # When the day volume already equals the night target (both 20%), the
    # pre_night_volume MUST still be recorded so that the night→day restore
    # returns to 20% — not the 100% fallback that the old omission caused.
    sched, vol = make(current=20)
    sched.tick(at("23:00"))
    assert nv._read_state_file().get("pre_night_volume") == 20
    sched.tick(at("08:00"))
    assert vol.sets == [20, 20]  # dim (no-op) then restore to the real day level


# --------------------------------------------------------------------------
# thread plumbing
# --------------------------------------------------------------------------


def test_scheduler_start_is_idempotent_and_stops():
    sched, _ = make()
    sched.poll_s = 0.01
    t1 = sched.start()
    t2 = sched.start()
    assert t1 is t2
    sched.stop()
    t1.join(timeout=2)
    assert not t1.is_alive()


# --------------------------------------------------------------------------
# /night_volume routes
# --------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(server.app)


def test_get_night_volume_status(client):
    r = client.get("/night_volume")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["phase"] in ("day", "night")
    assert body["start"] == "22:00" and body["volume_pct"] == 20


def test_post_night_volume_merges_and_reflects(client):
    r = client.post("/night_volume", json={"volume_pct": 30})
    assert r.status_code == 200 and r.json()["ok"] is True
    r = client.post("/night_volume", json={"start": "23:15"})
    assert r.status_code == 200
    got = client.get("/night_volume").json()
    assert got["volume_pct"] == 30 and got["start"] == "23:15"


def test_post_night_volume_400_on_bad_time(client):
    r = client.post("/night_volume", json={"start": "25:00"})
    assert r.status_code == 400 and r.json()["ok"] is False


def test_post_night_volume_rejects_unknown_field(client):
    r = client.post("/night_volume", json={"volume": 30})
    assert r.status_code == 422


# --------------------------------------------------------------------------
# notification-hold tie-in (quiet_notifications)
# --------------------------------------------------------------------------

def test_quiet_notifications_default_off_and_roundtrips():
    assert nv.config()["quiet_notifications"] is False
    nv.set_config(quiet_notifications=True)
    assert nv.config()["quiet_notifications"] is True
    nv.set_config(volume_pct=15)  # merge: flag survives an unrelated write
    assert nv.config()["quiet_notifications"] is True


def test_seconds_until_end_handles_wraparound():
    # window ends 07:00; at 21:00 that's 10h away (next morning)
    assert nv.NightVolumeScheduler._seconds_until_end(at("21:00"), "07:00") == 10 * 3600
    # at 06:30 it's 30 min away (same morning)
    assert nv.NightVolumeScheduler._seconds_until_end(at("06:30"), "07:00") == 30 * 60


def test_tick_opens_quiet_window_while_night_when_enabled():
    nv.set_config(enabled=True, start="20:15", end="07:00", quiet_notifications=True)
    held = []
    sched = nv.NightVolumeScheduler(controller=FakeVolume(),
                                    quiet_fn=lambda secs: held.append(secs))
    sched.tick(at("21:00"))  # in the night window
    assert held and held[-1] == 10 * 3600  # quiet window opened until 07:00


def test_tick_skips_quiet_refresh_when_deadline_unmoved():
    """Issue #46 item 3: same night-end must not fsync every 60 s poll."""
    nv.set_config(enabled=True, start="20:15", end="07:00", quiet_notifications=True)
    held = []
    sched = nv.NightVolumeScheduler(controller=FakeVolume(),
                                    quiet_fn=lambda secs: held.append(secs))
    sched.tick(at("21:00"))  # day->night: open once until 07:00
    sched.tick(at("21:01"))  # next poll; remaining dropped by 60 s
    sched.tick(at("23:00"))  # hours later, same window end
    assert held == [10 * 3600]


def test_tick_reopens_quiet_window_on_new_scheduler():
    """A mid-night restart (new scheduler) still opens once."""
    nv.set_config(enabled=True, start="20:15", end="07:00", quiet_notifications=True)
    held = []

    def qfn(secs):
        held.append(secs)

    nv.NightVolumeScheduler(controller=FakeVolume(), quiet_fn=qfn).tick(at("21:00"))
    nv.NightVolumeScheduler(controller=FakeVolume(), quiet_fn=qfn).tick(at("23:00"))
    assert held == [10 * 3600, 8 * 3600]


def test_tick_refreshes_quiet_window_when_end_moves():
    nv.set_config(enabled=True, start="20:15", end="07:00", quiet_notifications=True)
    held = []
    sched = nv.NightVolumeScheduler(controller=FakeVolume(),
                                    quiet_fn=lambda secs: held.append(secs))
    sched.tick(at("21:00"))
    nv.set_config(end="08:00")
    sched.tick(at("21:01"))
    assert held == [10 * 3600, 11 * 3600 - 60]


def test_tick_does_not_hold_when_flag_off_or_daytime():
    held = []

    def qfn(secs):
        held.append(secs)

    nv.set_config(enabled=True, start="20:15", end="07:00", quiet_notifications=False)
    nv.NightVolumeScheduler(controller=FakeVolume(), quiet_fn=qfn).tick(at("21:00"))
    assert held == []  # flag off -> no hold
    nv.set_config(quiet_notifications=True)
    nv.NightVolumeScheduler(controller=FakeVolume(), quiet_fn=qfn).tick(at("12:00"))
    assert held == []  # daytime -> no hold


def test_tick_no_quiet_fn_is_safe():
    nv.set_config(enabled=True, start="20:15", end="07:00", quiet_notifications=True)
    # quiet_fn unset (None) -> night tick still dims, never raises
    assert nv.NightVolumeScheduler(controller=FakeVolume()).tick(at("21:00")) == "dimmed"


# --------------------------------------------------------------------------
# Chat must win over night dim
# --------------------------------------------------------------------------


def test_night_skips_dim_while_chat_active(tmp_path):
    """Day→night during a live chat: record phase, do NOT dim PCM."""
    ctl = FakeVolume(current=100)
    sched = nv.NightVolumeScheduler(
        controller=ctl, chat_active_fn=lambda: True,
    )
    nv.set_config(enabled=True, start="20:15", end="07:00", volume_pct=1)
    assert sched.tick(now=at("21:00")) == "deferred-chat"
    assert ctl.sets == []  # never touched the mixer
    assert ctl.current == 100
    st = json.loads((tmp_path / "night-volume.json").read_text())
    assert st["applied_phase"] == "night"
    assert st["pre_night_volume"] == 100


def test_night_redims_after_chat_when_volume_high(tmp_path):
    """Already in night phase, chat over, PCM still at 100 → re-dim."""
    nv.set_config(enabled=True, start="20:15", end="07:00", volume_pct=1)
    # Seed phase as night with pre_night=100 (keep config keys — config()
    # reads the same file, so a bare phase-only write would fall back to
    # defaults and treat 21:30 as daytime).
    st = json.loads((tmp_path / "night-volume.json").read_text())
    st.update({"applied_phase": "night", "pre_night_volume": 100})
    (tmp_path / "night-volume.json").write_text(json.dumps(st))
    ctl = FakeVolume(current=100)
    sched = nv.NightVolumeScheduler(
        controller=ctl, chat_active_fn=lambda: False,
    )
    assert sched.tick(now=at("21:30")) == "re-dimmed"
    assert ctl.sets == [1] and ctl.current == 1


def test_night_noop_while_chat_holds_100(tmp_path):
    """Already night + chat active + PCM at 100 → leave it alone."""
    nv.set_config(enabled=True, start="20:15", end="07:00", volume_pct=1)
    st = json.loads((tmp_path / "night-volume.json").read_text())
    st.update({"applied_phase": "night", "pre_night_volume": 80})
    (tmp_path / "night-volume.json").write_text(json.dumps(st))
    ctl = FakeVolume(current=100)
    sched = nv.NightVolumeScheduler(
        controller=ctl, chat_active_fn=lambda: True,
    )
    assert sched.tick(now=at("22:00")) == "deferred-chat"
    assert ctl.sets == []


def test_conv_is_active_accepts_fresh_activity_stamp(tmp_path, monkeypatch):
    """Night dim skip must see local-pipeline activity, not only CONV_ALIVE."""
    from reachy_subconscious_expression_app.audio import night_volume as nv
    from reachy_subconscious_expression_app.conscious import conv_activity as ca
    from reachy_subconscious_expression_app.agents import completion_handler as ch

    alive = tmp_path / "alive"
    act = tmp_path / "activity"
    monkeypatch.setattr(ch, "CONV_ALIVE_FILE", alive)
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", act)
    # No CONV_ALIVE, but fresh activity
    ca.mark_conversation_activity()
    assert nv._conv_is_active() is True

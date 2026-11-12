"""Thinking cue: trigger, motion, filler, per-scope settings, quiet gates."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.expression import think_cue as tc
from reachy_subconscious_expression_app.expression.anim_handoff import AnimHandoff
from reachy_subconscious_expression_app.subconscious import motor_state as ms


class _Lat:
    """Stand-in for TurnLatency so this file does not import fastrtc."""

    def __init__(self, now, turn_id=1):
        self._now = now
        self.t0 = now()

    def mark_cue_start(self):
        logging.getLogger("think_cue_test").info(
            "Local pipeline latency: stage=cue_start elapsed=%.2fs",
            self._now() - self.t0)

    def mark_filler_played(self):
        logging.getLogger("think_cue_test").info(
            "Local pipeline latency: stage=filler_played elapsed=%.2fs",
            self._now() - self.t0)

    def mark_first_audio(self):
        logging.getLogger("think_cue_test").info(
            "Local pipeline latency: stage=first_audio elapsed=%.2fs",
            self._now() - self.t0)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    monkeypatch.setenv("REACHY_SLEEP_LOCK_FILE", str(tmp_path / "sleep-lock"))
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "on")
    monkeypatch.setenv("REACHY_ESTOP_LATCH_FILE", str(tmp_path / "motor-estop"))
    monkeypatch.setenv("REACHY_ESTOP_PERSIST", "on")
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_FILE", str(tmp_path / "night-volume.json"))
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "0")
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor-state.json"))
    monkeypatch.setenv("REACHY_DESIRES_PATH", str(tmp_path / "desires.jsonl"))
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    monkeypatch.setattr(ms, "DEFAULT_STATE_FILE", tmp_path / "motor-state.json")
    us._cache["key"] = None
    us._cache["data"] = {}
    tc.reset_for_tests()
    yield
    tc.reset_for_tests()
    us._cache["key"] = None
    us._cache["data"] = {}


def _awake_motors():
    lc.write_guardian_state("LISTENING", statue=False, motor_estop=False,
                            sleep_locked=False)
    ms.write_state({"motors_at_rest": False})


def _lat(clock=None):
    now = clock or (lambda: 0.0)
    return _Lat(now, turn_id=1)


# ---- per-scope defaults -------------------------------------------------

def test_per_scope_defaults_are_motion_sound_motion_sound_off():
    assert tc.DEFAULTS == {
        "device": "motion+sound",
        "lan": "motion+sound",
        "cloud": "off",
    }
    assert tc.resolved_mode("device") == "motion+sound"
    assert tc.resolved_mode("lan") == "motion+sound"
    assert tc.resolved_mode("cloud") == "off"


def test_live_scope_switch_changes_resolved_mode():
    _awake_motors()
    ps.set_scope("device")
    assert ps.current() == "device"
    assert tc.resolved_mode() == "motion+sound"
    assert tc.start(_lat()) is True
    tc.cancel("test")
    ps.set_scope("cloud")
    assert ps.current() == "cloud"
    assert tc.resolved_mode() == "off"
    assert tc.start(_lat()) is False
    assert tc.is_active() is False
    us.set_value("think_cue_cloud", "motion")
    assert tc.resolved_mode() == "motion"
    assert tc.start(_lat()) is True
    tc.cancel("test")


def test_setting_round_trips_per_scope():
    for scope, val in (("device", "off"), ("lan", "motion"),
                       ("cloud", "motion+sound")):
        assert us.set_value(f"think_cue_{scope}", val) == val
        assert us.get(f"think_cue_{scope}") == val
        assert tc.resolved_mode(scope) == val


def test_bad_think_cue_value_is_refused():
    with pytest.raises(us.SettingError):
        us.set_value("think_cue_lan", "wiggle")
    assert us.get("think_cue_lan") is None


# ---- trigger / stop -----------------------------------------------------

def test_start_on_accepted_transcript_starts_motion_and_logs(caplog):
    _awake_motors()
    ps.set_scope("lan")
    lat = _lat()
    caplog.set_level(logging.INFO)
    assert tc.start(lat) is True
    assert tc.is_active() is True
    assert tc.motion_active() is True
    assert "stage=cue_start" in caplog.text
    # #180: antenna ponder is gone; motion is a single head target.
    assert tc.antenna_pose(0.4) is None
    target = tc.pending_head_target()
    assert target is not None and target.phase == "enter"
    assert target.antennas is None


def test_off_mode_does_not_start():
    _awake_motors()
    us.set_value("think_cue_lan", "off")
    ps.set_scope("lan")
    assert tc.start(_lat()) is False
    assert tc.is_active() is False
    assert tc.antenna_pose(0.5) is None


def test_motion_only_does_not_schedule_filler():
    _awake_motors()
    us.set_value("think_cue_lan", "motion")
    ps.set_scope("lan")
    clock = {"t": 0.0}
    tc.start(_lat(lambda: clock["t"]), now=0.0)
    clock["t"] = 2.0
    played = []
    assert tc.maybe_play_filler(now=2.0, play_fn=played.append) is False
    assert played == []


def test_start_sound_false_keeps_head_but_no_filler():
    _awake_motors()
    us.set_value("think_cue_lan", "motion+sound")
    ps.set_scope("lan")
    assert tc.start(_lat(), now=0.0, sound=False) is True
    assert tc.is_active() is True
    assert tc.want_sound() is False
    played = []
    assert tc.maybe_play_filler(now=5.0, play_fn=played.append) is False
    assert played == []


def test_stop_on_first_audio_returns_antennas_neutral(caplog):
    _awake_motors()
    ps.set_scope("lan")
    lat = _lat()
    caplog.set_level(logging.INFO)
    tc.start(lat)
    assert tc.pending_head_target() is not None
    tc.note_first_audio(lat)
    assert tc.is_active() is False
    assert tc.motion_active() is False
    assert tc.antenna_pose(1.0) is None
    assert tc.pending_head_target().phase == "leave"
    assert "stage=first_audio" in caplog.text


def test_cancel_and_barge_in_stop_cue():
    _awake_motors()
    ps.set_scope("lan")
    tc.start(_lat())
    tc.cancel("cancel")
    assert tc.is_active() is False
    tc.start(_lat())
    tc.cancel("barge-in")
    assert tc.is_active() is False
    assert tc.antenna_pose(0.3) is None


def test_error_stop_clears_cue():
    _awake_motors()
    ps.set_scope("lan")
    tc.start(_lat())
    tc.cancel("error")
    assert not tc.is_active()


# ---- filler -------------------------------------------------------------

def test_no_filler_when_reply_arrives_before_threshold():
    _awake_motors()
    ps.set_scope("lan")
    clock = {"t": 0.0}
    lat = _lat(lambda: clock["t"])
    tc.start(lat, now=0.0)
    clock["t"] = 0.5
    tc.note_first_audio(lat, now=0.5)
    played = []
    clock["t"] = 2.0
    assert tc.maybe_play_filler(now=2.0, play_fn=played.append) is False
    assert played == []


def test_at_most_one_filler_per_turn(caplog):
    _awake_motors()
    ps.set_scope("lan")
    caplog.set_level(logging.INFO)
    lat = _lat()
    tc.start(lat, now=0.0)
    played = []
    assert tc.maybe_play_filler(now=1.3, play_fn=played.append) is True
    assert tc.maybe_play_filler(now=2.6, play_fn=played.append) is False
    assert len(played) == 1
    assert played[0] in tc.FILLER_PHRASES
    assert "stage=filler_played" in caplog.text


def test_filler_race_guard_skips_when_reply_is_starting():
    _awake_motors()
    ps.set_scope("lan")
    tc.start(_lat(), now=0.0)
    played = []

    def play_and_start(phrase):
        played.append(phrase)
        tc.note_first_audio(_lat(), now=1.3)

    # Claim the reply first — play must not fire.
    tc.note_first_audio(_lat(), now=1.2)
    assert tc.maybe_play_filler(now=1.3, play_fn=play_and_start) is False
    assert played == []


def test_filler_rotates_and_does_not_repeat_back_to_back():
    _awake_motors()
    ps.set_scope("lan")
    seen = []
    for i in range(6):
        tc.reset_turn_only()
        tc.start(_lat(), now=0.0)
        tc.maybe_play_filler(now=2.0, play_fn=seen.append)
    assert set(seen) <= set(tc.FILLER_PHRASES)
    assert len(seen) == 6
    for a, b in zip(seen, seen[1:]):
        assert a != b


def test_no_filler_while_asleep_or_at_night(tmp_path, monkeypatch):
    _awake_motors()
    ps.set_scope("lan")
    played = []
    tc.start(_lat(), now=0.0)
    lc.write_guardian_state("SLEEPING")
    assert tc.maybe_play_filler(now=2.0, play_fn=played.append) is False

    lc.write_guardian_state("LISTENING")
    sleep_lock.lock("test")
    tc.reset_turn_only()
    tc.start(_lat(), now=0.0)
    assert tc.maybe_play_filler(now=2.0, play_fn=played.append) is False
    sleep_lock.unlock("test")

    monkeypatch.delenv("REACHY_NIGHT_VOLUME_ENABLED", raising=False)
    monkeypatch.setattr(nv, "status", lambda now=None: {"phase": "night"})
    tc.reset_turn_only()
    tc.start(_lat(), now=0.0)
    assert tc.maybe_play_filler(now=2.0, play_fn=played.append) is False
    assert played == []


def test_filler_marks_own_speech(monkeypatch):
    from reachy_subconscious_expression_app.core import barge_signal
    barge_signal.reset_for_tests()
    _awake_motors()
    ps.set_scope("lan")
    tc.start(_lat(), now=0.0)
    monkeypatch.setattr(tc, "_cached_filler_wav",
                        lambda phrase: Path("/tmp/fake-filler.wav"))
    marked = []

    def fake_play(path):
        marked.append(str(path))
        barge_signal.note_own_speech(0.4)
        return True

    monkeypatch.setattr(tc, "_play_cached_wav", fake_play)
    assert tc.maybe_play_filler(now=1.5) is True
    assert barge_signal.own_speech_playing()
    barge_signal.reset_for_tests()


def test_filler_skips_when_cache_misses(monkeypatch):
    _awake_motors()
    ps.set_scope("lan")
    tc.start(_lat(), now=0.0)
    monkeypatch.setattr(tc, "_cached_filler_wav", lambda phrase: None)
    assert tc.maybe_play_filler(now=1.5) is False


def test_long_filler_is_cut_for_reply():
    class _H:
        def __init__(self):
            self.killed = False

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    handle = _H()
    tc._filler_handle = handle
    tc._filler_started_at = 0.0
    tc._filler_duration_s = 2.0
    tc._clock = lambda: 0.1
    slept = []
    assert tc.yield_for_reply(sleep_fn=slept.append) == "cut"
    assert handle.killed is True
    assert slept == []


def test_short_filler_is_waited_for_reply():
    class _H:
        def kill(self):
            raise AssertionError("must not cut a short leftover")

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    tc._filler_handle = _H()
    tc._filler_started_at = 0.0
    tc._filler_duration_s = 0.25
    tc._clock = lambda: 0.0
    slept = []
    assert tc.yield_for_reply(sleep_fn=slept.append) == "wait"
    assert slept and slept[0] == pytest.approx(0.25)


def test_filler_delay_env(monkeypatch):
    monkeypatch.setenv("REACHY_THINK_FILLER_MS", "800")
    assert tc.filler_delay_s() == pytest.approx(0.8)
    monkeypatch.delenv("REACHY_THINK_FILLER_MS", raising=False)
    assert tc.filler_delay_s() == pytest.approx(1.2)


# ---- motion gates -------------------------------------------------------

def test_no_motion_while_sleeping_statue_lock_estop_or_motors_off():
    ps.set_scope("lan")
    lc.write_guardian_state("SLEEPING")
    assert tc.start(_lat()) is False

    lc.write_guardian_state("LISTENING", statue=True)
    ms.write_state({"motors_at_rest": False})
    assert tc.motion_allowed() is False

    lc.write_guardian_state("LISTENING", statue=False, motor_estop=True)
    assert tc.motion_allowed() is False

    lc.write_guardian_state("LISTENING", statue=False, motor_estop=False)
    sleep_lock.lock("test")
    assert tc.motion_allowed() is False
    sleep_lock.unlock("test")

    estop_latch.latch("test")
    assert tc.motion_allowed() is False
    estop_latch.clear("test")

    ms.write_state({"motors_at_rest": True})
    assert tc.motion_allowed() is False


def test_think_cue_does_not_pause_tracking_handoff():
    _awake_motors()
    ps.set_scope("lan")
    h = AnimHandoff(cooldown_s=0.0)
    assert h.motors_paused() is False
    tc.start(_lat())
    assert h.motors_paused() is False
    assert h.playing is False
    tc.note_first_audio(_lat())
    assert h.motors_paused() is False


def test_antenna_ponder_removed_no_10hz_writer(monkeypatch):
    """#180: the 10 Hz ±0.10 rad antenna sine is gone (jitter fix)."""
    _awake_motors()
    ps.set_scope("lan")
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.behaviours.antenna.allow_writes",
        lambda: True)
    written = []

    class _Reachy:
        def set_target(self, antennas=None):
            written.append(list(antennas))

    tc.start(_lat(), now=0.0)
    assert tc.antenna_pose(0.0) is None
    assert tc.antenna_pose(0.15) is None
    assert tc.apply_antennas(_Reachy()) is False
    tc.note_first_audio(_lat())
    assert tc.apply_antennas(_Reachy()) is False
    assert written == []

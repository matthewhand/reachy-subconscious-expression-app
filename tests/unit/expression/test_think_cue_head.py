"""#180 thinking cue: head-only, one writer, no 10 Hz antenna ponder."""
from __future__ import annotations

import logging

import pytest

from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.expression import think_cue as tc
from reachy_subconscious_expression_app.subconscious import motor_state as ms


class _Lat:
    def __init__(self, now):
        self._now = now
        self.t0 = now()
        self.cue_start_s = None
        self.first_audio_s = None

    def mark_cue_start(self):
        self.cue_start_s = self._now() - self.t0
        logging.getLogger("think_cue_head_test").info(
            "Local pipeline latency: stage=cue_start elapsed=%.2fs",
            self.cue_start_s)

    def mark_first_audio(self):
        self.first_audio_s = self._now() - self.t0
        logging.getLogger("think_cue_head_test").info(
            "Local pipeline latency: stage=first_audio elapsed=%.2fs",
            self.first_audio_s)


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
    ps.set_scope("lan")
    us.set_value("think_cue_lan", "motion")


def _lat(clock=None):
    return _Lat(clock or (lambda: 0.0))


# ---- amplitude / config --------------------------------------------------

def test_head_amplitude_caps_match_issue_180():
    assert tc.HEAD_ROLL_MAX_DEG == 6.0
    assert tc.HEAD_PITCH_MAX_DEG == 5.0
    assert tc.HEAD_YAW_MAX_DEG == 8.0
    amp = tc.head_amplitude_deg()
    assert 0.0 < amp["roll"] <= 6.0
    assert 0.0 <= amp["pitch"] <= 5.0
    assert 0.0 <= amp["yaw"] <= 8.0
    assert tc.GOTO_MIN_S <= tc.goto_duration_s() <= tc.GOTO_MAX_S
    assert tc.LEAVE_MIN_S <= tc.leave_duration_s() <= tc.LEAVE_MAX_S
    assert tc.head_timeout_s() == pytest.approx(15.0)


def test_head_amplitude_env_is_clamped_to_caps(monkeypatch):
    monkeypatch.setenv("REACHY_THINK_CUE_MAX_ROLL_DEG", "99")
    monkeypatch.setenv("REACHY_THINK_CUE_MAX_PITCH_DEG", "-1")
    monkeypatch.setenv("REACHY_THINK_CUE_MAX_YAW_DEG", "40")
    amp = tc.head_amplitude_deg()
    assert amp["roll"] == 6.0
    assert amp["pitch"] == 0.0
    assert amp["yaw"] == 8.0


def test_off_scope_setting_disables_head_cue():
    _awake_motors()
    us.set_value("think_cue_lan", "off")
    queued = []
    tc.set_enqueue(queued.append)
    assert tc.start(_lat()) is False
    assert queued == []
    assert tc.pending_head_target() is None


# ---- variants ------------------------------------------------------------

def test_variants_are_roll_glance_and_nod_and_stay_in_caps():
    names = {v["name"] for v in tc.HEAD_VARIANTS}
    assert names == {"tilt_left", "glance_aside", "tiny_nod"}
    seen = [tc.pick_variant() for _ in range(18)]
    assert set(seen) <= names
    assert len(set(seen)) >= 2
    for name in names:
        enter = tc.head_target_for(name, "enter")
        leave = tc.head_target_for(name, "leave")
        assert abs(enter.roll_deg) <= 6.0 + 1e-9
        assert abs(enter.pitch_deg) <= 5.0 + 1e-9
        assert abs(enter.yaw_deg) <= 8.0 + 1e-9
        assert enter.antennas is None
        assert leave.roll_deg == leave.pitch_deg == leave.yaw_deg == 0.0
        assert tc.GOTO_MIN_S <= enter.duration_s <= tc.GOTO_MAX_S
        assert tc.LEAVE_MIN_S <= leave.duration_s <= tc.LEAVE_MAX_S


# ---- state machine / latency --------------------------------------------

def test_start_within_300ms_of_speech_end_hands_desire_to_writer():
    _awake_motors()
    queued = []
    tc.set_enqueue(queued.append)
    clock = {"t": 0.0}
    lat = _lat(lambda: clock["t"])
    # t0 is t_speech_end.
    assert tc.start(lat, now=0.0) is True
    handed = queued[0]
    assert handed.primitives == [tc.THINK_HEAD_PRIMITIVE]
    assert handed.source == "reaction"
    assert lat.cue_start_s is not None
    assert lat.cue_start_s <= 0.300
    target = tc.pending_head_target()
    assert target is not None and target.phase == "enter"
    assert tc.WRITER_NAME == "desires_queue"


def test_ease_back_within_100ms_of_first_audio():
    _awake_motors()
    queued = []
    tc.set_enqueue(queued.append)
    clock = {"t": 0.0}
    lat = _lat(lambda: clock["t"])
    tc.start(lat, now=0.0)
    tc.consume_head_target()
    clock["t"] = 2.4
    tc.note_first_audio(lat, now=2.4)
    assert tc.is_active() is False
    leave = tc.pending_head_target()
    assert leave is not None and leave.phase == "leave"
    assert lat.first_audio_s is not None
    assert (clock["t"] - (lat.t0 + lat.first_audio_s)) <= 0.100
    assert queued[-1].primitives == [tc.THINK_HEAD_PRIMITIVE]


def test_drift_target_survives_missing_hold():
    _awake_motors()
    tc._hold = None
    target = tc.head_target_for("tilt_left", "drift")
    assert target.phase == "drift"
    assert abs(target.roll_deg) <= tc.HEAD_ROLL_MAX_DEG


def test_enqueue_failed_does_not_consume_command_slot(monkeypatch):
    _awake_motors()
    tc.set_enqueue(lambda desire: (_ for _ in ()).throw(RuntimeError("no")))
    assert tc.start(_lat(), now=0.0) is True
    assert tc._commands == 0
    assert tc.pending_head_target() is None


def test_at_most_three_motor_commands_across_20s_cue():
    _awake_motors()
    queued = []
    tc.set_enqueue(queued.append)
    tc.start(_lat(), now=0.0)
    tc.consume_head_target()
    assert tc.maybe_advance(now=4.1) is True
    assert tc.pending_head_target().phase == "drift"
    assert tc.pending_head_target().duration_s >= 4.0
    drift = tc.consume_head_target()
    assert abs(drift.roll_deg) <= 2.0 + 1e-9 or abs(drift.pitch_deg) <= 2.0 + 1e-9 \
        or abs(drift.yaw_deg) <= 2.0 + 1e-9
    tc.maybe_advance(now=10.0)
    tc.maybe_advance(now=16.0)
    tc.note_first_audio(_lat(), now=20.0)
    assert 2 <= len(queued) <= 3
    assert queued[-1].primitives == [tc.THINK_HEAD_PRIMITIVE] 


def test_cancel_error_timeout_and_noise_ease_home():
    _awake_motors()
    queued = []
    tc.set_enqueue(queued.append)
    for reason in ("error", "barge-in", "noise", "timeout"):
        tc.reset_turn_only()
        queued.clear()
        tc.start(_lat(), now=0.0)
        tc.consume_head_target()
        if reason == "timeout":
            assert tc.expire_if_needed(now=14.9) is False
            assert tc.expire_if_needed(now=15.0) is True
        else:
            tc.cancel(reason)
        assert tc.is_active() is False
        assert tc.pending_head_target().phase == "leave"


def test_estop_or_sleep_mid_cue_cancels_without_further_writes():
    _awake_motors()
    queued = []
    tc.set_enqueue(queued.append)
    tc.start(_lat(), now=0.0)
    tc.consume_head_target()
    n = len(queued)
    lc.write_guardian_state("LISTENING", statue=False, motor_estop=True)
    tc.maybe_advance(now=1.0)
    assert tc.is_active() is False
    assert len(queued) == n

    _awake_motors()
    queued.clear()
    tc.reset_turn_only()
    tc.start(_lat(), now=0.0)
    tc.consume_head_target()
    n = len(queued)
    estop_latch.latch("test")
    tc.cancel("estop")
    estop_latch.clear("test")
    assert len(queued) == n
    assert tc.pending_head_target() is None


def test_zero_commands_when_asleep_locked_statue_or_motors_off():
    queued = []
    tc.set_enqueue(queued.append)
    ps.set_scope("lan")
    us.set_value("think_cue_lan", "motion")

    lc.write_guardian_state("SLEEPING")
    ms.write_state({"motors_at_rest": False})
    assert tc.start(_lat()) is False

    lc.write_guardian_state("LISTENING", statue=True)
    assert tc.start(_lat()) is False

    lc.write_guardian_state("LISTENING", statue=False)
    sleep_lock.lock("test")
    assert tc.start(_lat()) is False
    sleep_lock.unlock("test")

    estop_latch.latch("test")
    assert tc.start(_lat()) is False
    estop_latch.clear("test")

    ms.write_state({"motors_at_rest": True})
    assert tc.start(_lat()) is False
    assert queued == []


def test_uses_shared_writer_once_not_a_tick_stream():
    _awake_motors()
    queued = []
    tc.set_enqueue(queued.append)
    tc.start(_lat(), now=0.0)
    tc.start(_lat(), now=0.05)
    assert len(queued) == 1
    assert tc.WRITER_NAME == "desires_queue"


def test_antenna_ponder_removed_apply_never_writes(monkeypatch):
    _awake_motors()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.behaviours.antenna.allow_writes",
        lambda: True)
    written = []

    class _Reachy:
        def set_target(self, antennas=None, **k):
            written.append(list(antennas) if antennas is not None else None)

    tc.start(_lat(), now=0.0)
    assert tc.antenna_pose(0.4) is None
    assert tc.apply_antennas(_Reachy()) is False
    tc.note_first_audio(_lat())
    assert tc.apply_antennas(_Reachy()) is False
    assert written == []


def test_think_cue_source_has_no_direct_motor_calls():
    from pathlib import Path
    src = Path(tc.__file__).read_text(encoding="utf-8")
    assert "set_target(" not in src
    assert "goto_target(" not in src

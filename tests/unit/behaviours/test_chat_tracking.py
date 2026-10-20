"""Chat tracking controller (issues #50 / #95): torso-first yaw split, head
for fine aim and beyond the torso limit, deadband, smoothing, safe limits,
lost-target -> neutral."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours.chat_tracking import (
    ChatTracker, Target, target_from_keypoints,
)
from tests.unit.guardian.test_statue_mode import env  # noqa: F401  (fixture)


def _kps(face=None, shoulders=None, n=17):
    k = [(0.0, 0.0, 0.0)] * n
    if face:
        k[0] = (face[0], face[1], 0.9)
    if shoulders:
        k[5] = (shoulders[0][0], shoulders[0][1], 0.9)
        k[6] = (shoulders[1][0], shoulders[1][1], 0.9)
    return k


def test_face_preferred_then_body_then_none():
    t = target_from_keypoints(_kps(face=(480, 120), shoulders=((400, 300), (560, 300))), 640, 480)
    assert t.kind == "face" and t.nx == 0.5 and t.ny == -0.5
    t = target_from_keypoints(_kps(shoulders=((400, 300), (560, 300))), 640, 480)
    assert t.kind == "body" and t.nx == 0.5 and t.ny < (300 - 240) / 240
    assert target_from_keypoints(_kps(), 640, 480) is None
    assert target_from_keypoints(None, 640, 480) is None


def test_deadband_no_command_for_tiny_offset():
    tr = ChatTracker()
    assert tr.step(Target(0.05, 0.05, "face"), 0.0) is None
    assert not tr.engaged


def test_small_offset_moves_head_only():
    tr = ChatTracker()
    cmd = tr.step(Target(0.3, 0.0, "face"), 0.0)       # right of centre
    assert cmd is not None and cmd.head_yaw < 0 and cmd.body_yaw == 0.0


def test_large_offset_turns_body_and_head_within_fine_range():
    tr = ChatTracker()
    cmd = None
    for i in range(6):
        cmd = tr.step(Target(-1.0, 0.0, "face"), float(i)) or cmd   # far left
    assert cmd.body_yaw > 0                                   # body turned left
    assert abs(cmd.head_yaw - cmd.body_yaw) <= tr.HEAD_FINE_DEG + 1e-6
    assert cmd.body_yaw <= tr.MAX_BODY_DEG


def test_smoothing_rate_limited_and_no_overshoot():
    tr = ChatTracker()
    cmd = tr.step(Target(-1.0, 0.0, "face"), 0.0)
    assert abs(cmd.head_yaw) <= tr.MAX_YAW_STEP_DEG + 1e-6   # one tick, bounded
    # Closed loop: a fixed person 30deg left; the camera error shrinks as we turn.
    person = 30.0
    for i in range(1, 30):
        nx = -(person - tr.gaze) / (tr.hfov / 2)
        tr.step(Target(nx, 0.0, "face"), float(i))
        assert tr.gaze <= person + 1e-6                       # never overshoots
    assert abs(person - tr.gaze) < tr.YAW_DEADBAND_DEG + 0.5


def test_pitch_clamped_and_signed():
    tr = ChatTracker()
    cmd = None
    for i in range(20):
        cmd = tr.step(Target(0.0, -1.0, "face"), float(i)) or cmd   # face high -> look up
    assert cmd.head_pitch == tr.PITCH_MIN


def test_lost_target_returns_to_neutral_after_timeout():
    tr = ChatTracker()
    for i in range(4):
        tr.step(Target(-1.0, 0.5, "face"), float(i))
    assert tr.engaged
    assert tr.step(None, 4.0) is None                         # < 3 s: hold
    t, cmd = 7.5, None
    while tr.engaged and t < 30:
        cmd = tr.step(None, t)
        t += 0.5
    assert not tr.engaged and cmd.reason == "lost->neutral"
    assert (cmd.body_yaw, cmd.head_yaw, cmd.head_pitch) == (0.0, 0.0, 0.0)
    assert tr.step(None, t + 1) is None                       # quiet afterwards


def test_pause_for_gesture_resyncs_without_counting_as_lost():
    tr = ChatTracker()
    tr.step(Target(-1.0, 0.0, "face"), 0.0)
    tr.pause(10.0)                                            # gesture played
    cmd = tr.step(None, 11.0)
    # Issue #77: identical resync of the last sent pose is not sent.
    assert cmd is None
    assert tr.step(None, 12.0) is None                        # not lost yet


def test_identical_resync_sends_nothing():
    tr = ChatTracker()
    first = tr.step(Target(-1.0, 0.0, "face"), 0.0)
    assert first is not None
    tr.pause(10.0)
    assert tr.step(None, 11.0) is None
    assert tr.step(None, 11.5) is None


def test_resync_sent_when_actual_pose_drifts_beyond_deadband():
    tr = ChatTracker()
    tr.step(Target(-1.0, 0.0, "face"), 0.0)
    tr.pause(10.0, actual=(0.0, 0.0, 0.0))                    # gesture yanked to centre
    cmd = tr.step(None, 11.0)
    assert cmd is not None and cmd.reason == "resync"


def test_release_returns_neutral_once():
    tr = ChatTracker()
    tr.step(Target(-1.0, 0.0, "face"), 0.0)
    cmd = tr.release()
    assert cmd.reason == "release" and cmd.body_yaw == 0.0 and cmd.head_yaw == 0.0
    assert tr.release() is None


# ---- orient on wave: torso first ----------------------------------------

def test_orient_turns_whole_body_head_centred_then_resyncs():
    tr = ChatTracker()
    cmd = tr.orient(Target(0.8, 0.0, "face"), 0.0)          # person to the right
    assert cmd.body_yaw < -20 and cmd.head_yaw == cmd.body_yaw
    assert cmd.duration == tr.ORIENT_DURATION_S
    # Identical re-assert after the greeting is not sent (#77).
    again = tr.step(None, 5.0)
    assert again is None
    drifted = tr.pause(6.0, actual=(0.0, 0.0, 0.0)) or tr.step(None, 7.0)
    assert drifted is not None and drifted.reason == "resync"
    assert drifted.body_yaw == cmd.body_yaw


def test_orient_without_person_does_nothing():
    tr = ChatTracker()
    assert tr.orient(None, 0.0) is None and not tr.engaged


def test_guardian_wave_turns_body_before_greeting(env, monkeypatch):  # noqa: F811
    import reachy_mini.utils as ru
    from tests.unit.guardian import test_statue_mode as tsm

    monkeypatch.setattr(ru, "create_head_pose", lambda **k: dict(k), raising=False)
    g, _hook = tsm._in_statue(env)
    events = []

    class _Rec:
        media = None

        def goto_target(self, **kw):
            events.append(("goto", kw["body_yaw"], kw["duration"]))

    g._reachy = _Rec()
    real_enqueue = g.queue.enqueue
    monkeypatch.setattr(g.queue, "enqueue",
                        lambda d: (events.append(("desire",)), real_enqueue(d))[1])
    monkeypatch.setattr(g._stop, "wait", lambda *_a, **_k: False)
    kps = [(0.0, 0.0, 0.0)] * 17
    kps[0] = (600.0, 200.0, 0.9)                             # face far right
    g._wave_last_sample = (kps, 640, 480)
    g._enqueue_wave_back_desire()
    assert events[0][0] == "goto" and events[0][1] < 0       # turned right first
    assert ("desire",) in events[1:]
    g._chat_track_release()                                  # chat not active yet
    assert [e for e in events if e[0] == "goto"] == [events[0]]   # hold: no swing back


# ---- motor-whine fix: smoothing, rate cap, send-deadband, body hold --------

def test_track_rate_capped_and_state_not_advanced_when_held(monkeypatch):
    monkeypatch.delenv("REACHY_TRACK_MIN_INTERVAL_S", raising=False)
    tr = ChatTracker()
    first = tr.step(Target(0.5, 0.0, "face"), 0.0)
    assert first is not None
    gaze = tr.gaze
    assert tr.step(Target(0.5, 0.0, "face"), 0.1) is None    # 10 Hz caller: held
    assert tr.gaze == gaze                                   # nothing integrated
    assert tr.step(Target(0.5, 0.0, "face"), 0.6) is not None


def test_keypoint_jitter_is_smoothed_into_few_commands(monkeypatch):
    """A still person whose detected face jitters +/-6 deg (beyond the 4 deg
    error deadband) around 10 deg left must settle and then stop producing
    commands. Before the fix this sent a goto on EVERY frame (60/60)."""
    monkeypatch.delenv("REACHY_MOTOR_DEADBAND_DEG", raising=False)
    tr = ChatTracker()
    person = 10.0
    cmds = []
    for i in range(60):
        jitter = 6.0 if i % 2 else -6.0
        nx = -((person + jitter) - tr.gaze) / (tr.hfov / 2)
        c = tr.step(Target(nx, 0.0, "face"), i * 0.6)
        if c is not None:
            cmds.append(c)
    assert len(cmds) <= 4                                    # settles, then quiet
    assert abs(tr.gaze - person) < tr.YAW_DEADBAND_DEG + 0.5


def test_head_only_correction_holds_body():
    tr = ChatTracker()
    c = tr.step(Target(0.3, 0.0, "face"), 0.0)              # inside head fine range
    assert c is not None and c.body_yaw == 0.0
    # First command after reset always carries the body (nothing sent yet)...
    assert c.body_changed
    c2 = tr.step(Target(0.3, 0.0, "face"), 1.0)
    # ...later head-only corrections leave the base servo alone.
    assert c2 is not None and not c2.body_changed


def test_body_resent_when_it_moves_and_on_resync():
    tr = ChatTracker()
    tr.step(Target(0.1, 0.0, "face"), 0.0)
    c = None
    for i in range(1, 6):
        c = tr.step(Target(-1.0, 0.0, "face"), float(i)) or c
    assert c is not None and c.body_changed and c.body_yaw > 0
    tr.pause(10.0, actual=(0.0, 0.0, 0.0))
    r = tr.step(None, 11.0)
    assert r.reason == "resync" and r.body_changed           # gesture moved it


def test_commands_stay_inside_limits_with_margin():
    from reachy_subconscious_expression_app.subconscious import sdk_limits
    tr = ChatTracker()
    tr.MAX_BODY_DEG = 400.0                                  # misconfigured
    tr.PITCH_MIN = -90.0
    c = None
    for i in range(80):
        c = tr.step(Target(-1.0, -1.0, "face"), float(i)) or c
    assert abs(c.body_yaw) <= sdk_limits.BODY_YAW_MAX - 5.0 + 1e-6
    assert c.head_pitch >= sdk_limits.HEAD_PITCH_MIN + 5.0 - 1e-6
    assert abs(c.head_yaw - c.body_yaw) <= sdk_limits.BODY_HEAD_YAW_DELTA_MAX - 5.0 + 1e-6


# ---- issue #95: torso-first error split ------------------------------------

def _drive(tr, nx, ny=0.0, n=8, t0=0.0, dt=1.0):
    cmd = None
    for i in range(n):
        cmd = tr.step(Target(nx, ny, "face"), t0 + i * dt) or cmd
    return cmd


def test_small_error_stays_on_head_torso_still():
    """Fine-band residual: head only, so the torso does not twitch."""
    tr = ChatTracker()
    cmd = tr.step(Target(0.2, 0.0, "face"), 0.0)   # ~7 deg, inside the band
    assert cmd is not None and cmd.body_yaw == 0.0
    assert cmd.head_yaw != 0.0
    assert abs(cmd.head_yaw - cmd.body_yaw) <= tr.HEAD_FINE_DEG


def test_large_error_goes_to_body_first_head_stays_small():
    """Far-left target: body yaw takes the turn; neck-relative head stays
    small for as long as the torso is not yet at its limit."""
    tr = ChatTracker()
    last_unsat = None
    for i in range(8):
        cmd = tr.step(Target(-1.0, 0.0, "face"), float(i))
        if cmd is None:
            continue
        if abs(cmd.body_yaw) < tr.MAX_BODY_DEG - 0.5:
            last_unsat = cmd
            assert abs(cmd.head_yaw - cmd.body_yaw) <= 6.0
    assert last_unsat is not None and last_unsat.body_yaw > 15.0


def test_torso_saturated_remainder_goes_to_head_up_to_sdk_limit():
    from reachy_subconscious_expression_app.core import setpoint_filter as spf
    from reachy_subconscious_expression_app.subconscious import sdk_limits

    tr = ChatTracker()
    tr.MAX_BODY_DEG = 20.0
    cmd = _drive(tr, -1.0, n=40)
    assert cmd is not None
    assert cmd.body_yaw == pytest.approx(20.0, abs=0.2)
    head_rel = cmd.head_yaw - cmd.body_yaw
    assert head_rel > tr.HEAD_FINE_DEG + 0.5
    margin = spf.limit_margin_deg()
    assert head_rel <= sdk_limits.BODY_HEAD_YAW_DELTA_MAX - margin + 1e-6
    assert head_rel <= sdk_limits.HEAD_YAW_MAX - margin + 1e-6


def test_torso_catchup_recentres_head_gaze_stays_on_target():
    """Torso was left of the look target; it takes the offset back, head
    re-centres toward 0 relative to the torso, gaze stays on the person."""
    tr = ChatTracker()
    tr.body = 70.0
    tr.gaze = 40.0
    tr.last_seen = 0.0
    last = None
    for i in range(12):
        last = tr.step(Target(0.0, 0.0, "face"), float(i + 1)) or last
    assert last is not None
    assert last.body_yaw < 55.0
    assert abs(last.head_yaw - 40.0) <= 5.0
    assert abs(last.head_yaw - last.body_yaw) < 8.0


def test_pitch_stays_on_head_while_yaw_goes_to_torso():
    tr = ChatTracker()
    cmd = _drive(tr, -1.0, ny=0.6, n=8)
    assert cmd is not None
    assert cmd.body_yaw > 0
    assert cmd.head_pitch > 0


def test_hysteresis_does_not_engage_body_just_outside_fine_band():
    """A look 21° off the torso is past the 20° band but inside the
    hysteresis; the torso must stay put so it does not hunt."""
    tr = ChatTracker()
    tr.body = 0.0
    tr.gaze = 21.0
    tr.last_seen = 0.0
    tr.step(Target(0.0, 0.0, "face"), 1.0)
    assert tr.body == pytest.approx(0.0, abs=0.05)


def test_hysteresis_stays_engaged_between_band_and_on_threshold():
    """Once the torso is turning, a residual still above the fine band
    keeps it engaged (catch-up) instead of dropping in and out."""
    tr = ChatTracker()
    tr.body = 0.0
    tr.gaze = 21.5
    tr.last_seen = 0.0
    tr._body_engaged = True
    tr.step(Target(0.0, 0.0, "face"), 1.0)
    assert tr.body > 0.5


def test_knobs_user_setting_beats_env_beats_default(monkeypatch):
    from reachy_subconscious_expression_app.behaviours import chat_tracking as ct
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.delenv(ct.FINE_BAND_ENV, raising=False)
    monkeypatch.delenv(ct.TORSO_SHARE_ENV, raising=False)
    monkeypatch.delenv(ct.TORSO_SPEED_ENV, raising=False)
    monkeypatch.delenv(ct.HEAD_RECENTER_ENV, raising=False)
    tr = ChatTracker()
    assert tr._fine_band() == pytest.approx(tr.HEAD_FINE_DEG)
    assert tr._torso_share() == pytest.approx(tr.TORSO_SHARE)
    assert tr._torso_speed() == pytest.approx(tr.TORSO_SPEED_DEG)
    assert tr._recenter_rate() == pytest.approx(tr.HEAD_RECENTER_DEG)

    monkeypatch.setenv(ct.FINE_BAND_ENV, "12")
    monkeypatch.setenv(ct.TORSO_SHARE_ENV, "0.7")
    monkeypatch.setenv(ct.TORSO_SPEED_ENV, "9")
    monkeypatch.setenv(ct.HEAD_RECENTER_ENV, "5")
    assert tr._fine_band() == pytest.approx(12.0)
    assert tr._torso_share() == pytest.approx(0.7)
    assert tr._torso_speed() == pytest.approx(9.0)
    assert tr._recenter_rate() == pytest.approx(5.0)

    us.set_value("track_fine_band_deg", 15)
    us.set_value("track_torso_share", 0.5)
    us.set_value("track_torso_speed_deg", 6)
    us.set_value("track_head_recenter_deg", 4)
    assert tr._fine_band() == pytest.approx(15.0)
    assert tr._torso_share() == pytest.approx(0.5)
    assert tr._torso_speed() == pytest.approx(6.0)
    assert tr._recenter_rate() == pytest.approx(4.0)


def test_chat_track_ineligible_under_sleep_estop_statue(env, monkeypatch):  # noqa: F811
    from reachy_subconscious_expression_app.subconscious.state_machine import State
    from tests.unit.guardian import test_statue_mode as tsm

    g, _ = tsm._in_statue(env)
    g._chat_active = lambda: True
    assert g._chat_track_eligible() is False          # motors-off / Statue

    g2, _ = tsm._guardian(env)
    g2._statue = False
    g2._chat_active = lambda: True
    g2._motor_estop.set()
    assert g2._chat_track_eligible() is False         # e-stop

    g3, _ = tsm._guardian(env, state=State.SLEEPING)
    g3._statue = False
    g3._chat_active = lambda: True
    assert g3._chat_track_eligible() is False         # Sleep (unchanged)


def test_chat_track_command_silent_under_statue_and_estop(env, monkeypatch):  # noqa: F811
    from tests.unit.guardian import test_statue_mode as tsm

    g, _ = tsm._in_statue(env)
    events = []

    class _Rec:
        def goto_target(self, **kw):
            events.append(kw)

    g._reachy = _Rec()
    from reachy_subconscious_expression_app.behaviours.chat_tracking import TrackCommand
    g._chat_track_command(TrackCommand(20.0, 20.0, 0.0, 0.4, "test"))
    assert events == []
    g._statue = False
    g._motor_estop.set()
    g._chat_track_command(TrackCommand(20.0, 20.0, 0.0, 0.4, "test"))
    assert events == []

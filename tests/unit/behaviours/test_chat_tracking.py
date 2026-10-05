"""Chat tracking controller (issue #50): body for big offsets, head for fine
aim, deadband, smoothing, safe limits, lost-target -> neutral."""

from __future__ import annotations

from reachy_subconscious_expression_app.behaviours.chat_tracking import (
    ChatTracker, Target, target_from_keypoints,
)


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
    assert cmd is not None and cmd.reason == "resync"         # re-assert pose
    assert tr.step(None, 12.0) is None                        # not lost yet


def test_release_returns_neutral_once():
    tr = ChatTracker()
    tr.step(Target(-1.0, 0.0, "face"), 0.0)
    cmd = tr.release()
    assert cmd.reason == "release" and cmd.body_yaw == 0.0 and cmd.head_yaw == 0.0
    assert tr.release() is None

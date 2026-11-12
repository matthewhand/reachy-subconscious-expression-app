"""Issue #84 — wave pose_runs vs diff_skips, noise-robust gate, forced pose,
Sleep idle (no camera), Statue two-stage counters.

Synthetic frames only; no camera images, no LAN / home paths.
"""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.guardian.wave_controller import (
    INELIGIBLE,
    WaveToChatController,
)
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_idle_cpu_82 import (
    _CountingPose,
    _QueueMedia,
    _bare_guardian,
    _moved_frame,
    _still_frame,
)


def _noisy_frame(base, sigma, rng):
    noise = rng.normal(0.0, sigma, base.shape)
    return np.clip(base.astype(np.float32) + noise, 0, 255).astype(np.uint8)


def _hand_frame(base=None, x=16, y=20, bw=28, bh=32, value=210):
    f = (base.copy() if base is not None else _still_frame(h=120, w=160))
    if base is None:
        f = _still_frame(h=120, w=160, value=40)
    f[y:y + bh, x:x + bw] = value
    return f


def _g(*, frames, pose=None, statue=True, sleeping=False):
    g = _bare_guardian(statue=statue, frames=frames, pose=pose)
    g._listener = None
    g._chat_active = lambda: False
    g._guard_mode_active = False
    g._active = SimpleNamespace(active=False)
    g._motor_estop = threading.Event()
    g._sleep_locked = lambda: False
    g._wave = WaveToChatController()
    g._wave_last_pose_ts = 0.0
    g.state = SimpleNamespace(current=State.SLEEPING if sleeping else State.IDLE)
    g._wave_stats_reset()
    return g


# ---- counters + heartbeat -------------------------------------------------


def test_identical_frames_skip_and_count_diff_skips():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    frames = [_still_frame() for _ in range(6)]
    g = _g(frames=frames, pose=pose)
    for i, _ in enumerate(frames):
        assert g._wave_grab_keypoints(now=10.0 + i) is None
    assert pose.calls == 0
    st = g._wave_stats
    assert st["diff_skips"] == 6
    assert st["pose_runs"] == 0
    assert st["stage1_ticks"] == 6
    assert st["stage1_motion"] == 0


def test_moving_block_runs_pose_and_counts_stage1_motion():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    base = _still_frame(h=120, w=160, value=40)
    frames = [base, _hand_frame(base, x=12), _hand_frame(base, x=60)]
    g = _g(frames=frames, pose=pose)
    assert g._wave_grab_keypoints(now=1.0) is None          # seed background
    assert g._wave_grab_keypoints(now=2.0) is not None      # block appeared
    assert g._wave_grab_keypoints(now=3.0) is not None      # block moved
    assert pose.calls == 2
    st = g._wave_stats
    assert st["pose_runs"] == 2
    assert st["diff_skips"] == 1
    assert st["stage1_ticks"] == 3
    assert st["stage1_motion"] == 2


def test_gaussian_noise_skips_at_least_80_percent():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    rng = np.random.default_rng(84)
    base = _still_frame(h=120, w=160, value=80)
    frames = [_noisy_frame(base, 4.0, rng) for _ in range(41)]
    g = _g(frames=frames, pose=pose)
    g._wave_grab_keypoints(now=1.0)                         # seed
    runs = 0
    for i in range(40):
        if g._wave_grab_keypoints(now=2.0 + i) is not None:
            runs += 1
    assert pose.calls == runs
    assert runs / 40 <= 0.20, f"noise ran pose on {runs}/40 frames"
    assert g._wave_stats["diff_skips"] >= 32


def test_forced_pose_after_timeout_on_still_scene():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    frames = [_still_frame() for _ in range(4)]
    g = _g(frames=frames, pose=pose)
    assert g._wave_grab_keypoints(now=100.0) is None
    assert g._wave_grab_keypoints(now=105.0) is None
    assert pose.calls == 0
    assert g._wave_grab_keypoints(now=110.1) is not None     # >= 10 s
    assert pose.calls == 1
    assert g._wave_stats["pose_runs"] == 1
    assert g._wave_stats["diff_skips"] == 2


def test_recent_person_still_skips_until_force():
    """Statue two-stage: no pose on a still scene just because someone was seen."""
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    g = _g(frames=[_still_frame() for _ in range(3)], pose=pose)
    g._wave_person_seen = True
    g._wave_person_seen_ts = 100.0
    g._wave_last_pose_ts = 100.0
    assert g._wave_grab_keypoints(now=100.4) is None
    assert pose.calls == 0
    assert g._wave_grab_keypoints(now=110.1) is not None
    assert pose.calls == 1


def test_diff_thresh_reads_user_settings_live():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    base = _still_frame(h=120, w=160, value=40)
    frames = [base, _hand_frame(base, x=20)]
    us.set_value("wave_diff_thresh", 0.99)                  # ignore real motion
    g = _g(frames=frames, pose=pose)
    g._wave_grab_keypoints(now=1.0)
    assert g._wave_grab_keypoints(now=2.0) is None
    assert pose.calls == 0
    us.set_value("wave_diff_thresh", 0.01)
    g2 = _g(frames=[base, _hand_frame(base, x=20)], pose=_CountingPose(
        kps=[(1.0, 2.0, 0.9)] * 17))
    g2._wave_grab_keypoints(now=1.0)
    assert g2._wave_grab_keypoints(now=2.0) is not None


def test_heartbeat_logs_pose_runs_diff_skips_and_stage1(caplog):
    pose = _CountingPose()
    frames = [_still_frame() for _ in range(4)]
    g = _g(frames=frames, pose=pose)
    for i, _ in enumerate(frames):
        g._wave_grab_keypoints(now=3.0 + i)
    with caplog.at_level(logging.INFO):
        assert g._wave_heartbeat(now=g._wave_stats_ts + g.WAVE_HEARTBEAT_S + 0.2)
    msg = [r.getMessage() for r in caplog.records if "heartbeat" in r.getMessage()]
    assert msg, "expected a wave-to-chat heartbeat line"
    line = msg[-1]
    assert "pose_runs=0" in line
    assert "diff_skips=4" in line
    assert "stage1_ticks=4" in line
    assert "stage1_motion=0" in line


# ---- Sleep: no camera work ------------------------------------------------


def test_sleep_wave_tick_zero_grabs_diff_and_pose_over_n_ticks():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    media = _QueueMedia([_moved_frame() for _ in range(25)])
    g = _g(frames=[_still_frame()], pose=pose, sleeping=True)
    g._reachy.media = media
    motion = []
    g._wave_has_motion = lambda frame: motion.append(1) or True
    n = 20
    for i in range(n):
        assert g._wave_tick(now=50.0 + i) == INELIGIBLE
    assert media.i == 0
    assert pose.calls == 0
    assert motion == []
    assert g._wave_stats["pose_runs"] == 0
    assert g._wave_stats["diff_skips"] == 0
    assert g._wave_stats["stage1_ticks"] == 0


def test_sleep_wave_loop_blocks_on_mode_event_not_camera():
    pose = _CountingPose()
    media = _QueueMedia([_moved_frame() for _ in range(8)])
    g = _g(frames=[_still_frame()], pose=pose, sleeping=True)
    g._reachy.media = media
    g._stop = threading.Event()
    g._wave_mode_event = threading.Event()
    ticks = []
    g._wave_tick = lambda now=None: ticks.append(1)
    g._chat_track_eligible = lambda: False
    g._chat_track_release = lambda: None
    g._wave_interval = lambda now=None: 0.01

    waited = []

    def _wait(timeout=None):
        waited.append(timeout)
        g._stop.set()
        return True

    g._wave_mode_event.wait = _wait
    # Bound: master's loop polls _stop.wait(interval) and never hits the
    # mode-event wait, so run it off-thread and stop after a short join.
    t = threading.Thread(target=g._wave_loop, name="wave-loop-test", daemon=True)
    t.start()
    t.join(timeout=0.35)
    g._stop.set()
    g._wave_mode_event.set()
    t.join(timeout=1.0)
    assert media.i == 0
    assert ticks == []
    assert pose.calls == 0
    assert waited, "Sleep must wait on the mode-change event, not poll the camera"
    assert all(t_out is None or t_out >= 10.0 for t_out in waited)


def test_stop_notifies_wave_loop_so_sleep_idle_can_exit():
    g = Guardian.__new__(Guardian)
    g._stop = threading.Event()
    g._wave_mode_event = threading.Event()
    g.stop()
    assert g._stop.is_set()
    assert g._wave_mode_event.is_set()


def test_wake_from_sleep_notifies_wave_loop(tmp_path, monkeypatch):
    """Waking (audio path) must unblock the parked wave loop."""
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        StateMachine,
    )

    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "state.json"))
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
                 conscious=SimpleNamespace(
                     start=lambda: None, stop=lambda: None,
                     is_active=lambda: False),
                 reachy=None)
    g._restore_volume_on_wake = lambda **_k: None
    g._spawn_subconscious = lambda: None
    g._prepare_vision_budget = lambda: None
    g._arm_wake_word = lambda: None
    g._clear_sleep_sensitivity = lambda: None
    g._enqueue_wake_ack_flick = lambda: None
    g._start_conversation = lambda **_k: None
    g._ensure_motors_energized = lambda *_a, **_k: None
    g._publish_state = lambda: None
    g._sleep_locked = lambda: False
    g._wave_mode_event.clear()
    assert g.wake(reason="test", start_conversation=False, deliberate=True)
    assert g.state.current == State.IDLE
    assert g._wave_mode_event.is_set()


# ---- chatting unchanged ---------------------------------------------------


def test_chat_track_still_runs_pose_on_still_frames():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    g = _g(frames=[_still_frame() for _ in range(3)], pose=pose)
    for _ in range(3):
        kps, _w, _h = g._chat_track_grab()
        assert kps is not None
    assert pose.calls == 3
    assert g._wave_stats["pose_runs"] == 0          # chat path is not the gate

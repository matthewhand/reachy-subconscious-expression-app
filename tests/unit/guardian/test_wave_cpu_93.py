"""Issue #93 — Statue stage-1 after motors-off peek: reset, settle,
adaptive floor, heartbeat numbers. Synthetic frames only.
"""

from __future__ import annotations

import logging
import re
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from reachy_subconscious_expression_app.behaviours import wave_motion as wm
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
from tests.unit.guardian.test_wave_cpu_84 import _g, _hand_frame, _noisy_frame


def _bright_frame(h=120, w=160, value=200):
    return np.full((h, w, 3), value, dtype=np.uint8)


def _sag_frame(base, shift):
    return np.roll(base, shift=int(shift), axis=0)


def _statue_stubs(g):
    """Bare guardian: enough for _enter_statue / _apply_statue_peek."""
    g._prepare_statue_budget = lambda: None
    g._idle = SimpleNamespace(reset=lambda: None)
    g._arm_wake_word = lambda: None
    g._publish_state = lambda: None
    g._notify_wave_loop = lambda: None
    g._record_peek_view = lambda: None
    g._statue_peek_blocked = lambda: False
    g._wave_mode_event = threading.Event()
    if not hasattr(g, "state") or g.state is None:
        g.state = SimpleNamespace(current=State.IDLE)
    return g


# ---- reset on mode / peek --------------------------------------------------


def test_enter_statue_reseeds_so_new_view_is_not_all_motion():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    dark = _still_frame(h=120, w=160, value=40)
    bright = _bright_frame()
    g = _g(frames=[dark, dark, dark], pose=pose)
    _statue_stubs(g)
    assert g._wave_grab_keypoints(now=1.0) is None
    assert g._wave_grab_keypoints(now=2.0) is None
    g._reachy.media = _QueueMedia([bright] * 6)
    g._enter_statue("peek-rest")
    motion = 0
    for i in range(5):
        if g._wave_grab_keypoints(now=10.0 + i) is not None:
            motion += 1
    # First post-reset frame seeds; the rest of a still new view must skip.
    assert motion <= 1
    assert g._wave_stats["diff_skips"] >= 4
    assert g._wave_stats["stage1_motion"] <= 1


def test_apply_statue_peek_starts_settle_and_reseeds(monkeypatch):
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    base = _still_frame(h=120, w=160, value=70)
    g = _g(frames=[base], pose=pose)
    _statue_stubs(g)
    g._wave_grab_keypoints(now=1.0)
    called = {}

    def _peek(reachy, blocked_fn=None):
        called["ok"] = True
        return True

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.statue_peek.apply_peek",
        _peek)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.statue_peek.peek_pose",
        lambda: SimpleNamespace(yaw_deg=32, pitch_deg=-18, roll_deg=16,
                                ease_s=0.4, hold_s=0.15))
    assert g._apply_statue_peek() is True
    assert called["ok"] is True
    gate = g._wave_motion_gate()
    assert gate.background is None
    assert gate.settling(now=0.0) or gate.settle_until > 0
    # Sag during the settle window must not run pose (except a 10 s force).
    g._wave_last_pose_ts = 100.0
    g._reachy.media = _QueueMedia([_sag_frame(base, i) for i in range(1, 6)])
    now0 = gate.settle_until - 2.0
    if now0 < 0:
        now0 = 0.1
    hits = 0
    for i in range(5):
        if g._wave_grab_keypoints(now=now0 + 0.2 * i) is not None:
            hits += 1
    assert hits == 0
    assert g._wave_stats["stage1_motion"] == 0


def test_wave_on_torque_off_helper_starts_settle():
    g = _g(frames=[_still_frame()], pose=_CountingPose())
    g._wave_on_view_change(now=50.0, settle=True)
    gate = g._wave_motion_gate()
    assert gate.background is None
    assert gate.settling(50.1) is True
    assert gate.settling(50.0 + wm.DEFAULT_SETTLE_S + 0.1) is False


# ---- after settle: skip rate + real motion ---------------------------------


def test_after_settle_still_scene_skips_and_wave_runs_next_tick():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    base = _still_frame(h=120, w=160, value=50)
    g = _g(frames=[base], pose=pose)
    g._wave_on_view_change(now=10.0, settle=True)
    g._wave_last_pose_ts = 10.0
    # During settle: sag frames, no pose.
    g._reachy.media = _QueueMedia([_sag_frame(base, 1), _sag_frame(base, 2)])
    assert g._wave_grab_keypoints(now=10.2) is None
    assert g._wave_grab_keypoints(now=10.4) is None
    assert pose.calls == 0
    # After settle: parked still view seeds / skips, then a hand runs pose.
    parked = _sag_frame(base, 2)
    g._reachy.media = _QueueMedia(
        [parked, parked, parked, _hand_frame(parked, x=18)])
    t = 10.0 + wm.DEFAULT_SETTLE_S + 0.2
    assert g._wave_grab_keypoints(now=t) is None
    assert g._wave_grab_keypoints(now=t + 0.2) is None
    assert g._wave_grab_keypoints(now=t + 0.4) is None
    assert g._wave_grab_keypoints(now=t + 0.6) is not None
    assert pose.calls == 1
    assert g._wave_stats["pose_runs"] == 1


def test_forced_pose_still_runs_every_10s_during_and_after_settle():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    frames = [_still_frame() for _ in range(4)]
    g = _g(frames=frames, pose=pose)
    g._wave_on_view_change(now=100.0, settle=True)
    g._wave_last_pose_ts = 90.0
    assert g._wave_grab_keypoints(now=100.1) is not None     # forced
    assert pose.calls == 1
    assert g._wave_grab_keypoints(now=105.0) is None
    assert g._wave_grab_keypoints(now=110.2) is not None     # forced again
    assert pose.calls == 2


# ---- heartbeat numbers -----------------------------------------------------


def test_heartbeat_logs_stage1_diff_mean_max_and_thresh(caplog):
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
    for key in ("stage1_diff_mean=", "stage1_diff_max=", "stage1_thresh="):
        assert key in line, line
    nums = {k: float(v) for k, v in
            re.findall(r"(stage1_diff_mean|stage1_diff_max|stage1_thresh)="
                       r"(-?\d+(?:\.\d+)?)", line)}
    assert nums["stage1_diff_mean"] >= 0.0
    assert nums["stage1_diff_max"] >= nums["stage1_diff_mean"]
    assert nums["stage1_thresh"] > 0.0
    # Existing #84 counters stay on the line.
    assert "pose_runs=" in line and "diff_skips=" in line
    assert "stage1_ticks=" in line and "stage1_motion=" in line


# ---- Sleep parked; knobs live ---------------------------------------------


def test_sleep_wave_tick_still_zero_grabs():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    media = _QueueMedia([_moved_frame() for _ in range(8)])
    g = _g(frames=[_still_frame()], pose=pose, sleeping=True)
    g._reachy.media = media
    for i in range(12):
        assert g._wave_tick(now=80.0 + i) == INELIGIBLE
    assert media.i == 0
    assert pose.calls == 0
    assert g._wave_stats["stage1_ticks"] == 0


def test_settle_and_noise_k_read_user_settings_live():
    us.set_value("wave_settle_s", 6.0)
    us.set_value("wave_noise_k", 4.0)
    g = _g(frames=[_still_frame()], pose=_CountingPose())
    assert g._wave_settle_s() == pytest.approx(6.0)
    assert g._wave_noise_k() == pytest.approx(4.0)
    g._wave_on_view_change(now=1.0, settle=True)
    assert g._wave_motion_gate().settling(6.9) is True
    assert g._wave_motion_gate().settling(7.1) is False


def test_noisy_still_after_peek_reset_skips_at_least_80_percent():
    """The #92 regression: new peek view + sensor noise must skip again."""
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    rng = np.random.default_rng(93)
    base = _bright_frame(value=110)
    g = _g(frames=[_still_frame(value=30)], pose=pose)
    g._wave_grab_keypoints(now=1.0)                 # old (pre-peek) view
    g._wave_on_view_change(now=2.0, settle=True)
    g._wave_last_pose_ts = 2.0
    t = 2.0 + wm.DEFAULT_SETTLE_S + 0.1
    g._reachy.media = _QueueMedia([_noisy_frame(base, 4.0, rng) for _ in range(41)])
    g._wave_grab_keypoints(now=t)                   # seed new view
    runs = 0
    for i in range(40):
        if g._wave_grab_keypoints(now=t + 0.2 + i) is not None:
            runs += 1
    assert runs / 40 <= 0.20, f"post-peek noise ran pose on {runs}/40 frames"
    assert g._wave_stats["diff_skips"] >= 32

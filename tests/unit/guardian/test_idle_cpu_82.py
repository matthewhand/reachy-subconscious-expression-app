"""Issue #82 — idle Statue CPU: skip pose on still frames, slower idle
interval, camera capture throttle. Synthetic frames only; no images."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from tests.unit.behaviours.wave_synth import wave_sequence
from tests.unit.guardian.test_wave_wiring import _Hook, _ScriptedPose


def _still_frame(h=72, w=128, value=40):
    return np.full((h, w, 3), value, dtype=np.uint8)


def _moved_frame(h=72, w=128, value=40, stripe=200):
    f = np.full((h, w, 3), value, dtype=np.uint8)
    f[:, 20:40] = stripe
    return f


class _QueueMedia:
    """Returns scripted numpy frames in order, then repeats the last."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.i = 0

    def get_frame(self):
        f = self.frames[self.i] if self.i < len(self.frames) else self.frames[-1]
        self.i += 1
        return f


class _CountingPose:
    def __init__(self, kps=None):
        self.calls = 0
        self.kps = kps

    def primary_keypoints(self, frame):
        self.calls += 1
        return self.kps


def _bare_guardian(*, statue=True, frames=None, pose=None, seq=None):
    g = Guardian.__new__(Guardian)
    g._reachy = SimpleNamespace(media=_QueueMedia(frames or [_still_frame()]))
    g._wave_pose = pose if pose is not None else _CountingPose()
    g._wave_last_sample = (None, 0, 0)
    g._wave_person_seen = False
    g._wave_person_seen_ts = 0.0
    g._wave_burst_until = 0.0
    g._wave_grey = None
    g._wave_last_pose_ts = 0.0
    g._wave_motion = None
    g._statue = statue
    g._statue_camera_ts = 0.0
    # Minimal wave controller for interval tests.
    g._wave = SimpleNamespace(detector=SimpleNamespace(hand_raised=False))
    return g


def _full_guardian(tmp_path, *, frames, pose_seq=None):
    hook = _Hook()
    reachy = SimpleNamespace(media=_QueueMedia(frames))
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
                 conscious=hook, reachy=reachy)
    g._restore_volume_on_wake = lambda **_k: None
    g.touch_activity = lambda: None
    g._statue = True
    g._wait_in_statue = True
    seq = pose_seq if pose_seq is not None else wave_sequence(fps=4.0, seconds=4.0)
    g._wave_pose = _ScriptedPose(seq)
    return g, hook, seq


# ---- frame-diff skip before pose ------------------------------------------


def test_still_frames_skip_pose_when_nobody_was_seen():
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    frames = [_still_frame() for _ in range(6)]
    g = _bare_guardian(frames=frames, pose=pose)
    for _ in frames:
        assert g._wave_grab_keypoints() is None
    assert pose.calls == 0


def test_motion_runs_pose_and_wave_still_triggers(tmp_path):
    seq = wave_sequence(fps=4.0, seconds=4.0)
    # Distinct frames so the greyscale diff sees motion on every sample.
    frames = [_moved_frame(stripe=40 + (i * 17) % 180) for i in range(len(seq))]
    g, hook, seq = _full_guardian(tmp_path, frames=frames, pose_seq=seq)
    out = [g._wave_tick(now=t) for t, _k in seq]
    assert out.count("triggered") == 1
    assert hook.events == ["start"]
    # Chat starts on trigger and later ticks become ineligible — pose must
    # have run on the moving frames that built the wave, not been skipped.
    assert g._wave_pose.calls >= 4


def test_recent_person_still_skips_pose_without_motion():
    """Issue #84: Statue two-stage — stillness skips pose even if someone
    was just seen. The forced 10 s check (tested in test_wave_cpu_84)
    is what catches a slowly entering person."""
    pose = _CountingPose(kps=[(1.0, 2.0, 0.9)] * 17)
    frames = [_still_frame() for _ in range(3)]
    g = _bare_guardian(frames=frames, pose=pose)
    g._wave_person_seen = True
    g._wave_person_seen_ts = 100.0
    g._wave_last_pose_ts = 100.0
    kps = g._wave_grab_keypoints(now=100.5)
    assert kps is None
    assert pose.calls == 0


def test_opaque_frame_does_not_skip_pose():
    """Existing tests feed object() frames; unknown frames must still pose."""
    pose = _CountingPose(kps=[(0.0, 0.0, 1.0)] * 17)
    g = _bare_guardian(pose=pose)
    g._reachy.media = SimpleNamespace(get_frame=lambda: object())
    assert g._wave_grab_keypoints() is not None
    assert pose.calls == 1


# ---- runtime idle interval ------------------------------------------------


def test_statue_idle_interval_defaults_near_1_5s():
    g = _bare_guardian(statue=True)
    g._wave_person_seen = False
    interval = g._wave_interval(now=50.0)
    assert 1.4 <= interval <= 1.6


def test_idle_interval_reads_user_settings_live():
    g = _bare_guardian(statue=True)
    g._wave_person_seen = False
    us.set_value("wave_idle_interval_s", 2.0)
    assert g._wave_interval(now=10.0) == 2.0
    us.set_value("wave_idle_interval_s", 2.5)
    assert g._wave_interval(now=11.0) == 2.5


def test_person_and_burst_intervals_unchanged_in_statue():
    g = _bare_guardian(statue=True)
    us.set_value("wave_idle_interval_s", 2.0)
    g._wave_person_seen = True
    assert g._wave_interval(now=20.0) == Guardian.WAVE_PERSON_INTERVAL_S
    g._wave.detector.hand_raised = True
    assert g._wave_interval(now=21.0) == Guardian.WAVE_BURST_INTERVAL_S


def test_non_statue_idle_interval_stays_class_default():
    g = _bare_guardian(statue=False)
    g._wave_person_seen = False
    assert g._wave_interval(now=30.0) == Guardian.WAVE_IDLE_INTERVAL_S


# ---- Statue camera capture throttle ---------------------------------------


def test_statue_throttles_stream_capture_to_3fps(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    grabs = []
    g = _bare_guardian(statue=True)
    g._guard_mode_active = False
    g._grab_live_jpeg = lambda: grabs.append(1) or b"\xff\xd8x"
    # 20 reconciles in one second — Statue must stay at <= 3 fps.
    for i in range(20):
        g._reconcile_camera_stream(now=100.0 + i * 0.05)
    assert 1 <= len(grabs) <= 3


def test_camera_capture_restored_on_leave_statue(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    grabs = []
    g = _bare_guardian(statue=True)
    g._guard_mode_active = False
    g._grab_live_jpeg = lambda: grabs.append(1) or b"\xff\xd8x"
    g._reconcile_camera_stream(now=1.0)
    g._statue = False
    g._statue_camera_ts = 0.0
    g._reconcile_camera_stream(now=1.05)
    g._reconcile_camera_stream(now=1.10)
    # Awake: every reconcile may grab (no 3 fps cap).
    assert len(grabs) >= 3

"""Issue #111 — guardian idle-CPU policy: RTSP rate, restore-before-wake,
wave-to-wake still works, Sleep does not grab camera, statue_rest unchanged."""

from __future__ import annotations

from types import SimpleNamespace

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.core import daemon_idle
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.behaviours.wave_synth import wave_sequence
from tests.unit.guardian.test_idle_cpu_82 import (
    _bare_guardian,
    _full_guardian,
    _moved_frame,
)


def test_statue_rtsp_is_1fps_and_wave_gate_stays_3fps(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    camera_stream.set_publish_fps(5)
    camera_stream._reset_live_view_for_tests()
    grabs = []
    g = _bare_guardian(statue=True)
    g._guard_mode_active = False
    g.state = SimpleNamespace(current=State.IDLE)
    g.conscious = SimpleNamespace(is_active=lambda: False)
    g._grab_live_jpeg = lambda: grabs.append(1) or b"\xff\xd8x"
    for i in range(20):
        g._reconcile_camera_stream(now=100.0 + i * 0.05)
    assert camera_stream.publish_fps() == 1
    assert 1 <= len(grabs) <= 3


def test_rtsp_restored_on_live_view_in_statue(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    camera_stream._reset_live_view_for_tests()
    g = _bare_guardian(statue=True)
    g._guard_mode_active = False
    g.state = SimpleNamespace(current=State.IDLE)
    g.conscious = SimpleNamespace(is_active=lambda: False)
    g._grab_live_jpeg = lambda: b"\xff\xd8x"
    g._reconcile_camera_stream(now=1.0)
    assert camera_stream.publish_fps() == 1
    camera_stream.note_live_view(ttl_s=30.0)
    g._reconcile_camera_stream(now=2.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_ACTIVE_FPS


def test_rtsp_restored_on_chat_or_leave_statue(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    camera_stream._reset_live_view_for_tests()
    g = _bare_guardian(statue=True)
    g._guard_mode_active = False
    g.state = SimpleNamespace(current=State.IDLE)
    g.conscious = SimpleNamespace(is_active=lambda: True)
    g._grab_live_jpeg = lambda: b"\xff\xd8x"
    g._reconcile_camera_stream(now=1.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_ACTIVE_FPS
    g.conscious = SimpleNamespace(is_active=lambda: False)
    g._statue = False
    g._statue_camera_ts = 0.0
    g._reconcile_camera_stream(now=2.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_ACTIVE_FPS


def test_sleep_does_not_grab_camera_when_no_live_view(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    camera_stream._reset_live_view_for_tests()
    grabs = []
    g = _bare_guardian(statue=False)
    g._guard_mode_active = False
    g.state = SimpleNamespace(current=State.SLEEPING)
    g.conscious = SimpleNamespace(is_active=lambda: False)
    g._grab_live_jpeg = lambda: grabs.append(1) or b"x"
    g._reconcile_camera_stream(now=1.0)
    assert grabs == []
    assert camera_stream.publish_fps() == camera_stream.RTSP_SLEEP_FPS


def test_wave_still_triggers_in_statue(tmp_path):
    seq = wave_sequence(fps=4.0, seconds=4.0)
    frames = [_moved_frame(stripe=40 + (i * 17) % 180) for i in range(len(seq))]
    g, hook, seq = _full_guardian(tmp_path, frames=frames, pose_seq=seq)
    out = [g._wave_tick(now=t) for t, _k in seq]
    assert out.count("triggered") == 1
    assert hook.events == ["start"]


def test_energize_restores_control_rate_before_torque(monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(
        daemon_idle, "restore_control_rate",
        lambda: order.append("restore") or {"applied": True},
    )
    g = Guardian.__new__(Guardian)
    g._motor_estop = SimpleNamespace(is_set=lambda: False)
    g._stop = SimpleNamespace(is_set=lambda: False)
    g._subconscious = SimpleNamespace(
        motors_resting=True,
        request_energize=lambda: order.append("energize"),
    )
    assert g._ensure_motors_energized("wake") is True
    assert order[:2] == ["restore", "energize"]


def test_watchdog_slows_when_motors_rest():
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    class _R:
        def get_current_joint_positions(self):
            return [0.0] * 5, [0.0, 0.0]

    w = MotorWatchdog(_R())
    live = w.poll_interval_s()
    w.set_motors_resting(True)
    rest = w.poll_interval_s()
    assert rest >= 0.5
    assert rest > live
    w.set_motors_resting(False)
    assert w.poll_interval_s() == live

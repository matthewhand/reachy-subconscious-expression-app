"""Issue #111 — RTSP re-publisher 1 fps in Statue, restore on live view."""

from __future__ import annotations

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.core import live_contracts


def test_idle_and_active_fps_constants():
    assert camera_stream.RTSP_IDLE_FPS == 1
    assert camera_stream.RTSP_ACTIVE_FPS == 5


def test_set_publish_fps_writes_requested_rate(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "_PID_FILE", tmp_path / "rtsp.pid")
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"\xff\xd8" + b"x" * 40)
    monkeypatch.setattr(live_contracts, "camera_frame_file", lambda: frame)
    cmds: list[list[str]] = []

    class _Popen:
        def __init__(self, cmd, **_kw):
            cmds.append(list(cmd))
            self.pid = 4242
            self._dead = False

        def poll(self):
            return None if not self._dead else 0

        def terminate(self):
            self._dead = True

        def wait(self, timeout=2):
            return 0

        def kill(self):
            self._dead = True

    monkeypatch.setattr(camera_stream.subprocess, "Popen", _Popen)
    camera_stream._proc = None
    camera_stream.set_publish_fps(1)
    camera_stream.set_enabled(True)
    camera_stream.start_publisher()
    assert cmds, "in-repo publisher should have started"
    assert cmds[-1][cmds[-1].index("--fps") + 1] == "1"
    assert camera_stream._FPS_FILE.read_text().strip() == "1"

    camera_stream.set_publish_fps(5)
    assert camera_stream._FPS_FILE.read_text().strip() == "5"
    camera_stream.stop_publisher()


def test_set_publish_fps_writes_only_on_change(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")
    camera_stream._reset_live_view_for_tests()
    writes = []
    real = camera_stream._write_fps_file

    def spy(fps):
        writes.append(int(fps))
        return real(fps)

    monkeypatch.setattr(camera_stream, "_write_fps_file", spy)
    assert camera_stream.set_publish_fps(5) is False
    assert writes == []
    assert camera_stream.set_publish_fps(1) is True
    assert writes == [1]
    assert camera_stream.set_publish_fps(1) is False
    assert writes == [1]


def test_live_viewer_uses_module_lock():
    import inspect
    import threading
    import time

    src = inspect.getsource(camera_stream.live_viewer)
    assert "_lock" in src
    assert "_lock" in inspect.getsource(camera_stream.live_view_active)
    camera_stream._reset_live_view_for_tests()
    errors = []

    def worker():
        try:
            with camera_stream.live_viewer():
                time.sleep(0.01)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert camera_stream._live_viewers == 0


def test_live_view_lease_and_context_manager():
    camera_stream._reset_live_view_for_tests()
    assert camera_stream.live_view_active() is False
    camera_stream.note_live_view(ttl_s=30.0)
    assert camera_stream.live_view_active() is True
    camera_stream._reset_live_view_for_tests()
    with camera_stream.live_viewer():
        assert camera_stream.live_view_active() is True
    assert camera_stream.live_view_active() is False

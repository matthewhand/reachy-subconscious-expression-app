"""Persistent camera/RTSP stream toggle — /camera/stream.

GET reports enabled (default ON). POST flips it (FAMILY). The file is isolated
to tmp_path; the RTSP publisher is not spawned.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "_PID_FILE", tmp_path / "rtsp.pid")
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")

    class _Popen:
        def __init__(self, cmd, **_kw):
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
    camera_stream.stop_publisher()


def test_get_default_on(client):
    r = client.get("/camera/stream")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["rtsp_url"] == camera_stream.rtsp_url()
    assert body["rtsp_running"] is False


def test_post_disable_then_get(client):
    r = client.post("/camera/stream", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["enabled"] is False
    assert r.json()["rtsp_url"] is None
    assert client.get("/camera/stream").json()["enabled"] is False
    assert camera_stream.CAMERA_STREAM_FILE.read_text().strip() == "off"


def test_post_reenable(client):
    client.post("/camera/stream", json={"enabled": False})
    r = client.post("/camera/stream", json={"enabled": True})
    assert r.status_code == 200
    assert r.json()["enabled"] is True
    assert client.get("/camera/stream").json()["enabled"] is True


def test_mjpeg_forbidden_when_off(client):
    client.post("/camera/stream", json={"enabled": False})
    r = client.get("/camera/stream.mjpg")
    assert r.status_code == 403
    assert r.json()["ok"] is False


def test_capture_forbidden_when_off(client):
    client.post("/camera/stream", json={"enabled": False})
    r = client.post("/camera/capture")
    assert r.status_code == 403
    assert r.json()["ok"] is False
    assert "disabled" in (r.json().get("error") or "").lower()


def test_status_no_frame_still_starts_publisher(tmp_path, monkeypatch):
    """Sleep / boot with no JPEG: publisher still listens (dark-frame hold)."""
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "_PID_FILE", tmp_path / "rtsp.pid")
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")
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
    camera_stream.set_enabled(True)
    st = camera_stream.status()
    assert st["enabled"] is True
    assert st["rtsp_running"] is True
    assert cmds, "publisher must start without a prior camera frame"
    assert "ffmpeg" not in (st.get("rtsp_error") or "").lower()
    camera_stream.stop_publisher()

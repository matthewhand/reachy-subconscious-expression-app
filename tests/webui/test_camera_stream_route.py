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


@pytest.mark.parametrize("guardian", [
    None,
    {"state": "IDLE", "guard_mode_engaged": False},
    {"state": "SLEEPING", "guard_mode_engaged": True},
    {"state": "IDLE", "guard_mode_engaged": True, "motor_estop": True},
])
def test_live_camera_requires_engaged_awake_guard(client, monkeypatch, guardian):
    lc = server.live_contracts
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)

    def unexpected_read(*args):
        pytest.fail("blocked WebUI request read the live frame or enqueued a capture")

    monkeypatch.setattr(lc, "read_camera_frame", unexpected_read)
    monkeypatch.setattr(lc, "write_guardian_request", unexpected_read)
    assert camera_stream.enabled()
    for path in ("/camera/stream.mjpg", "/camera/latest.jpg", "/guard/stream"):
        assert client.get(path).status_code == 403, path
    assert client.post("/camera/capture").status_code == 403
    meta = client.get("/camera/latest").json()
    assert meta["ok"] is False and meta["bytes"] == 0 and meta["age_s"] is None


@pytest.mark.parametrize("path", ["/camera/latest.jpg", "/camera/stream.mjpg", "/guard/stream"])
def test_guard_revoked_during_frame_read(client, monkeypatch, path):
    guardian = {"state": "IDLE", "guard_mode_engaged": True}
    lc = server.live_contracts
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)

    def late_frame():
        guardian["guard_mode_engaged"] = False
        return b"late-frame"

    monkeypatch.setattr(lc, "read_camera_frame", late_frame)
    response = client.get(path)
    if path.endswith(".jpg"):
        assert response.status_code == 403
    else:
        assert response.status_code == 200 and response.content == b""
    assert b"late-frame" not in response.content


def test_guard_allows_webcam_jpeg(client, monkeypatch):
    lc = server.live_contracts
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: {
        "state": "IDLE", "guard_mode_engaged": True,
    })
    monkeypatch.setattr(lc, "read_camera_frame", lambda: b"current frame")
    response = client.get("/camera/latest.jpg")
    assert response.status_code == 200 and response.content == b"current frame"
    assert response.headers["cache-control"] == "no-store"
    client.post("/camera/stream", json={"enabled": False})
    assert client.get("/camera/latest.jpg").status_code == 403

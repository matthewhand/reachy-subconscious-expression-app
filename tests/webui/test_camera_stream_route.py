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
    {"state": "LISTENING", "guard_mode_engaged": False},
    {"state": "IDLE", "guard_mode_engaged": False, "motor_estop": True},
    {"state": "SLEEPING", "guard_mode_engaged": True},
    {"state": "IDLE", "guard_mode_engaged": True, "motor_estop": True},
])
def test_live_camera_blocks_unavailable_sleeping_or_estopped_guardian(client, monkeypatch, guardian):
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
        guardian["state"] = "SLEEPING"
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


def test_statue_serves_jpeg_and_metadata_without_enabling_guard(client, monkeypatch):
    lc = server.live_contracts
    guardian = {"state": "IDLE", "guard_mode_engaged": False}
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)
    monkeypatch.setattr(lc, "read_camera_frame", lambda: b"statue-frame")
    monkeypatch.setattr(lc, "camera_frame_age_s", lambda: 0.1)
    monkeypatch.setattr(lc, "write_guardian_request",
                        lambda *_args: pytest.fail("viewing a frame queued a robot command"))

    response = client.get("/camera/latest.jpg")
    assert response.status_code == 200
    assert response.content == b"statue-frame"
    assert response.headers["cache-control"] == "no-store"
    meta = client.get("/camera/latest").json()
    assert meta["ok"] is True
    assert meta["blocked"] is None
    assert meta["bytes"] == len(b"statue-frame")
    assert meta["stale"] is False
    assert client.get("/guard/stream").status_code == 403
    assert guardian["guard_mode_engaged"] is False


def test_statue_capture_requests_only_a_fresh_camera_frame(client, monkeypatch, tmp_path):
    lc = server.live_contracts
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: {
        "state": "IDLE", "guard_mode_engaged": False,
    })
    frame = tmp_path / "captured.jpg"
    monkeypatch.setattr(lc, "camera_frame_file", lambda: frame)
    monkeypatch.setattr(lc, "camera_frame_age_s", lambda: 0.0 if frame.exists() else None)
    verbs = []

    def capture(verb):
        verbs.append(verb)
        frame.write_bytes(b"fresh-statue-frame")
        return True

    monkeypatch.setattr(lc, "write_guardian_request", capture)
    response = client.post("/camera/capture")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert verbs == [lc.VERB_CAPTURE]
    assert frame.read_bytes() == b"fresh-statue-frame"


@pytest.mark.parametrize("revoke", ["sleep", "stop", "stream_off", "offline"])
@pytest.mark.parametrize("path", ["/camera/latest.jpg", "/camera/latest", "/camera/stream.mjpg"])
def test_statue_revocation_during_frame_read(client, monkeypatch, path, revoke):
    lc = server.live_contracts
    guardian = {"state": "IDLE", "guard_mode_engaged": False}
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)

    def frame():
        if revoke == "sleep":
            guardian["state"] = "SLEEPING"
        elif revoke == "stop":
            guardian["motor_estop"] = True
        elif revoke == "offline":
            guardian.clear()
        else:
            camera_stream.CAMERA_STREAM_FILE.write_text("off")
        return b"revoked-frame"

    monkeypatch.setattr(lc, "read_camera_frame", frame)
    monkeypatch.setattr(lc, "camera_frame_age_s", lambda: 0.0)
    response = client.get(path)
    assert b"revoked-frame" not in response.content
    if path.endswith(".jpg"):
        assert response.status_code == 403
    elif path.endswith(".mjpg"):
        assert response.status_code == 200 and response.content == b""
    else:
        assert response.json()["ok"] is False
        assert response.json()["bytes"] == 0


def test_statue_mjpeg_delivers_frame_then_stops_on_sleep(client, monkeypatch):
    lc = server.live_contracts
    guardian = {"state": "IDLE", "guard_mode_engaged": False}
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)
    monkeypatch.setattr(lc, "read_camera_frame", lambda: b"statue-stream-frame")
    monkeypatch.setattr(server.time, "sleep", lambda _: guardian.update(state="SLEEPING"))
    response = client.get("/camera/stream.mjpg")
    assert response.status_code == 200
    assert response.content.count(b"statue-stream-frame") == 1
    assert response.headers["cache-control"] == "no-store"
    assert camera_stream._live_viewers == 0


def test_statue_capture_stops_waiting_when_sleep_begins(client, monkeypatch):
    lc = server.live_contracts
    guardian = {"state": "IDLE", "guard_mode_engaged": False}
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)
    verbs = []

    def capture(verb):
        verbs.append(verb)
        guardian["state"] = "SLEEPING"
        return True

    monkeypatch.setattr(lc, "write_guardian_request", capture)
    response = client.post("/camera/capture")
    assert response.status_code == 403
    assert verbs == [lc.VERB_CAPTURE]


def test_statue_capture_rechecks_permission_after_frame_check(client, monkeypatch, tmp_path):
    lc = server.live_contracts
    guardian = {"state": "IDLE", "guard_mode_engaged": False}
    monkeypatch.setattr(lc, "read_live_guardian_state", lambda: guardian)
    frame = tmp_path / "captured.jpg"
    frame.write_bytes(b"frame")
    monkeypatch.setattr(lc, "camera_frame_file", lambda: frame)
    monkeypatch.setattr(lc, "write_guardian_request", lambda _: True)

    def age():
        guardian["state"] = "SLEEPING"
        return 0.0

    monkeypatch.setattr(lc, "camera_frame_age_s", age)
    assert client.post("/camera/capture").status_code == 403


@pytest.mark.parametrize("guardian", [
    {"state": "IDLE", "online": False},
    {"state": "IDLE", "updated_at": 1.0},
])
def test_statue_camera_rejects_stopped_or_stale_guardian(client, monkeypatch, guardian):
    monkeypatch.setattr(server.live_contracts, "read_guardian_state", lambda _: guardian)
    assert client.get("/camera/latest.jpg").status_code == 403
    assert client.post("/camera/capture").status_code == 403

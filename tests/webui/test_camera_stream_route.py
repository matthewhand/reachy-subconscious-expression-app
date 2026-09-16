"""Persistent camera/RTSP stream toggle — /camera/stream.

GET reports enabled (default ON). POST flips it (FAMILY). The file is isolated
to tmp_path; ffmpeg is stubbed so tests never spawn a publisher.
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
    monkeypatch.setattr(camera_stream, "ffmpeg_bin", lambda: None)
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


def test_latest_jpeg_forbidden_when_off(client, tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts as lc
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"\xff\xd8fakejpeg")
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(frame))
    client.post("/camera/stream", json={"enabled": False})
    r = client.get("/camera/latest.jpg")
    assert r.status_code == 403
    meta = client.get("/camera/latest")
    assert meta.status_code == 403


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


def test_status_helper_without_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    camera_stream.set_enabled(True)
    st = camera_stream.status()
    assert st["enabled"] is True
    assert "ffmpeg not installed" in (st.get("rtsp_error") or "")

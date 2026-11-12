"""Issue #116 — in-repo RTSP publisher honours 1/5 fps and ignores PATH ffmpeg."""

from __future__ import annotations

import socket
import sys
import threading
import time

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.behaviours import rtsp_publisher
from reachy_subconscious_expression_app.core import live_contracts


# Minimal baseline 8×8 grayscale JPEG (SOF0 + DQT + SOS) for RTP packing tests.
_TINY_JPEG = bytes.fromhex(
    "ffd8"
    "ffe000104a46494600010100000100010000"
    "ffdb004300"
    + ("10" * 64)
    + "ffc0000b080008000801011100"
    "ffc4001f000001050101010101010000000000000000"
    "000102030405060708090a0b"
    "ffc4001f100001050101010101010000000000000000"
    "0102030405060708090a0b"
    "ffda0008010100003f00"
    "7f"
    "ffd9"
)


class _Popen:
    def __init__(self, cmd, **_kw):
        self.cmd = list(cmd)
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


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "_PID_FILE", tmp_path / "rtsp.pid")
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"\xff\xd8" + b"x" * 40)
    monkeypatch.setattr(live_contracts, "camera_frame_file", lambda: frame)
    camera_stream._proc = None
    camera_stream._reset_live_view_for_tests()
    return frame


def test_publisher_module_constant_is_in_repo():
    assert camera_stream.PUBLISHER_MODULE == (
        "reachy_subconscious_expression_app.behaviours.rtsp_publisher"
    )


def test_start_publisher_launches_in_repo_module_not_path_ffmpeg(
        tmp_path, monkeypatch):
    frame = _isolate(tmp_path, monkeypatch)
    cmds: list[list[str]] = []

    def _popen(cmd, **kw):
        cmds.append(list(cmd))
        return _Popen(cmd, **kw)

    monkeypatch.setattr(camera_stream.subprocess, "Popen", _popen)
    camera_stream.set_publish_fps(1)
    camera_stream.set_enabled(True)
    camera_stream.start_publisher()
    assert cmds, "in-repo publisher should have started"
    cmd = cmds[-1]
    assert cmd[0] == sys.executable
    assert cmd[1:3] == ["-m", camera_stream.PUBLISHER_MODULE]
    assert "ffmpeg" not in " ".join(cmd)
    assert "--fps" in cmd
    assert cmd[cmd.index("--fps") + 1] == "1"
    assert "--port" in cmd
    assert cmd[cmd.index("--port") + 1] == str(camera_stream.RTSP_PORT_DEFAULT)
    assert "--path" in cmd
    assert cmd[cmd.index("--path") + 1] == camera_stream.RTSP_PATH
    assert "--frame" in cmd
    assert cmd[cmd.index("--frame") + 1] == str(frame)
    assert "--fps-file" in cmd
    camera_stream.stop_publisher()


def test_set_publish_fps_writes_file_and_does_not_restart(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    cmds: list[list[str]] = []

    def _popen(cmd, **kw):
        cmds.append(list(cmd))
        return _Popen(cmd, **kw)

    monkeypatch.setattr(camera_stream.subprocess, "Popen", _popen)
    camera_stream.set_enabled(True)
    camera_stream.set_publish_fps(1)
    camera_stream.start_publisher()
    assert len(cmds) == 1
    first_proc = camera_stream._proc
    camera_stream.set_publish_fps(5)
    assert len(cmds) == 1, "hot fps change must not spawn a new process"
    assert camera_stream._proc is first_proc
    assert camera_stream._FPS_FILE.read_text().strip() == "5"
    camera_stream.stop_publisher()


def test_rtsp_url_keeps_live_path_and_port():
    assert camera_stream.RTSP_PATH == "live"
    assert camera_stream.RTSP_PORT_DEFAULT == 8554
    url = camera_stream.rtsp_url()
    assert url.endswith(":8554/live")
    assert url.startswith("rtsp://")


def test_status_does_not_mention_ffmpeg(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    camera_stream.set_enabled(True)
    st = camera_stream.status()
    assert st["enabled"] is True
    assert st["rtsp_url"].endswith("/live")
    err = (st.get("rtsp_error") or "").lower()
    assert "ffmpeg" not in err


def test_read_fps_honours_file_over_fallback(tmp_path):
    p = tmp_path / "fps"
    p.write_text("1\n", encoding="ascii")
    assert rtsp_publisher.read_fps(p, fallback=5) == 1
    p.write_text("5", encoding="ascii")
    assert rtsp_publisher.read_fps(p, fallback=1) == 5
    assert rtsp_publisher.read_fps(tmp_path / "missing", fallback=5) == 5
    p.write_text("nope", encoding="ascii")
    assert rtsp_publisher.read_fps(p, fallback=5) == 5


def test_frame_interval_is_inverse_of_fps():
    assert rtsp_publisher.frame_interval(1) == 1.0
    assert rtsp_publisher.frame_interval(5) == 0.2
    assert rtsp_publisher.frame_interval(0) == 1.0


def test_session_does_not_stream_until_play():
    sess = rtsp_publisher.RtspSession(path="live")
    assert sess.streaming is False
    sess.handle("OPTIONS", "rtsp://0.0.0.0:8554/live", {})
    sess.handle("DESCRIBE", "rtsp://0.0.0.0:8554/live", {})
    code, _hdr, _body = sess.handle(
        "SETUP", "rtsp://0.0.0.0:8554/live/track1",
        {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"},
    )
    assert code == 200
    assert sess.streaming is False
    code, _hdr, _body = sess.handle(
        "PLAY", "rtsp://0.0.0.0:8554/live", {})
    assert code == 200
    assert sess.streaming is True
    sess.handle("TEARDOWN", "rtsp://0.0.0.0:8554/live", {})
    assert sess.streaming is False


def test_describe_sdp_advertises_jpeg_on_live_path():
    sess = rtsp_publisher.RtspSession(path="live")
    code, headers, body = sess.handle(
        "DESCRIBE", "rtsp://127.0.0.1:8554/live", {})
    assert code == 200
    assert "application/sdp" in headers.get("Content-Type", "")
    assert "m=video" in body
    assert "JPEG" in body
    assert "track1" in body


def test_jpeg_rtp_packets_nonempty_for_valid_jpeg():
    packets = rtsp_publisher.jpeg_rtp_packets(
        _TINY_JPEG, seq=1, timestamp=0, ssrc=1)
    assert packets, "valid JPEG must produce at least one RTP packet"
    # RTP header is 12 bytes; JPEG payload header is 8.
    assert all(len(p) > 20 for p in packets)
    # Marker bit on the last packet.
    assert packets[-1][1] & 0x80


def test_publisher_argv_defaults_match_ha_contract():
    ns = rtsp_publisher.parse_args([
        "--frame", "/tmp/reachy-camera-frame.jpg",
    ])
    assert ns.port == 8554
    assert ns.path == "live"
    assert ns.fps == 5


def test_serve_answers_options_without_sending_rtp(tmp_path):
    """Listen-only until PLAY: OPTIONS must work; no RTP on the wire yet."""
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(_TINY_JPEG)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    args = rtsp_publisher.parse_args([
        "--frame", str(frame),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--path", "live",
        "--fps", "1",
    ])
    stop = threading.Event()
    t = threading.Thread(target=rtsp_publisher.serve, args=(args, stop),
                         daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 2.0
        client = None
        while time.monotonic() < deadline:
            try:
                client = socket.create_connection(("127.0.0.1", port), timeout=0.2)
                break
            except OSError:
                time.sleep(0.02)
        assert client is not None, "publisher did not accept a connection"
        client.settimeout(2.0)
        client.sendall(
            b"OPTIONS rtsp://127.0.0.1:%d/live RTSP/1.0\r\n"
            b"CSeq: 1\r\n\r\n" % port
        )
        data = client.recv(1024)
        assert data.startswith(b"RTSP/1.0 200")
        assert b"DESCRIBE" in data
        leftover = b""
        client.settimeout(0.3)
        try:
            leftover = client.recv(64)
        except TimeoutError:
            leftover = b""
        assert b"$" not in leftover, "must not send interleaved RTP before PLAY"
        client.close()
    finally:
        stop.set()
        t.join(timeout=2.0)

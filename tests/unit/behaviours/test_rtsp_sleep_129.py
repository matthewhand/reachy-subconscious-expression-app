"""Issue #129 — Sleep RTSP keepalive: last live JPEG, no capture/encode.

TDD: Sleep re-sends the already-encoded last frame (or one cached dark
frame) at the keepalive interval. Statue stays 1 fps, awake 5 fps.
"""

from __future__ import annotations

import argparse
import socket
import struct
import threading
import time
from types import SimpleNamespace

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.behaviours import rtsp_publisher
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_idle_cpu_82 import _bare_guardian

# Same tiny JPEG used by the #116 RTP tests — a valid already-encoded frame.
_LIVE = bytes.fromhex(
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
_LIVE_B = _LIVE[:-2] + b"\x00\xff\xd9"


def test_sleep_keepalive_is_slowest_typical_client_interval():
    """5 s (0.2 fps): slowest in the 2–5 s band that still beats a 5 s
    ffmpeg/HA ``stimeout`` because PLAY sends a frame immediately."""
    assert camera_stream.RTSP_SLEEP_INTERVAL_S == 5.0
    assert camera_stream.RTSP_SLEEP_FPS == 0.2
    assert camera_stream.RTSP_IDLE_FPS == 1
    assert camera_stream.RTSP_ACTIVE_FPS == 5
    assert rtsp_publisher.frame_interval(camera_stream.RTSP_SLEEP_FPS) == 5.0


def test_set_publish_fps_writes_sleep_keepalive(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")
    camera_stream._reset_live_view_for_tests()
    assert camera_stream.set_publish_fps(camera_stream.RTSP_SLEEP_FPS) is True
    assert camera_stream.publish_fps() == camera_stream.RTSP_SLEEP_FPS
    assert camera_stream._FPS_FILE.read_text().strip() == "0.2"


def test_read_fps_honours_fractional_sleep_rate(tmp_path):
    p = tmp_path / "fps"
    p.write_text("0.2\n", encoding="ascii")
    assert rtsp_publisher.read_fps(p, fallback=5) == 0.2


def test_hold_freezes_last_live_jpeg_without_rereading(tmp_path):
    rtsp_publisher.reset_hold_for_tests()
    p = tmp_path / "frame.jpg"
    p.write_bytes(_LIVE)
    assert rtsp_publisher.load_stream_jpeg(p, hold=False) == _LIVE
    p.write_bytes(_LIVE_B)
    assert rtsp_publisher.load_stream_jpeg(p, hold=True) == _LIVE
    p.write_bytes(b"")
    assert rtsp_publisher.load_stream_jpeg(p, hold=True) == _LIVE


def test_hold_without_prior_frame_uses_dark_encoded_once(tmp_path):
    rtsp_publisher.reset_hold_for_tests()
    p = tmp_path / "missing.jpg"
    first = rtsp_publisher.load_stream_jpeg(p, hold=True)
    second = rtsp_publisher.load_stream_jpeg(p, hold=True)
    dark = rtsp_publisher.dark_frame_jpeg()
    assert first[:2] == b"\xff\xd8"
    assert first == dark == second
    assert rtsp_publisher.dark_frame_encode_count() == 1


def test_hold_snapshots_leftover_file_then_freezes(tmp_path):
    """Boot already in Sleep: leftover JPEG is the last live frame."""
    rtsp_publisher.reset_hold_for_tests()
    p = tmp_path / "frame.jpg"
    p.write_bytes(_LIVE)
    assert rtsp_publisher.load_stream_jpeg(p, hold=True) == _LIVE
    p.write_bytes(_LIVE_B)
    assert rtsp_publisher.load_stream_jpeg(p, hold=True) == _LIVE


def test_release_hold_resumes_live_file_reads(tmp_path):
    rtsp_publisher.reset_hold_for_tests()
    p = tmp_path / "frame.jpg"
    p.write_bytes(_LIVE)
    rtsp_publisher.load_stream_jpeg(p, hold=False)
    p.write_bytes(_LIVE_B)
    rtsp_publisher.load_stream_jpeg(p, hold=True)
    assert rtsp_publisher.load_stream_jpeg(p, hold=False) == _LIVE_B


def _g_sleep(tmp_path, monkeypatch, *, live_view=False):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    camera_stream._reset_live_view_for_tests()
    if live_view:
        camera_stream.note_live_view(ttl_s=30.0)
    grabs = []
    g = _bare_guardian(statue=False)
    g._guard_mode_active = False
    g.state = SimpleNamespace(current=State.SLEEPING)
    g.conscious = SimpleNamespace(is_active=lambda: False)
    g._grab_live_jpeg = lambda: grabs.append(1) or b"x"
    return g, grabs


def test_sleep_sets_keepalive_fps_and_does_not_grab(tmp_path, monkeypatch):
    g, grabs = _g_sleep(tmp_path, monkeypatch)
    g._reconcile_camera_stream(now=1.0)
    assert grabs == []
    assert camera_stream.publish_fps() == camera_stream.RTSP_SLEEP_FPS


def test_sleep_does_not_grab_even_with_live_view(tmp_path, monkeypatch):
    g, grabs = _g_sleep(tmp_path, monkeypatch, live_view=True)
    g._reconcile_camera_stream(now=1.0)
    assert grabs == []
    assert camera_stream.publish_fps() == camera_stream.RTSP_SLEEP_FPS


def test_statue_stays_1fps_and_awake_5fps(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    camera_stream._reset_live_view_for_tests()
    g = _bare_guardian(statue=True)
    g._guard_mode_active = False
    g.state = SimpleNamespace(current=State.IDLE)
    g.conscious = SimpleNamespace(is_active=lambda: False)
    g._grab_live_jpeg = lambda: b"\xff\xd8x"
    g._statue_camera_due = lambda now=None: False
    g._reconcile_camera_stream(now=1.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_IDLE_FPS

    g._statue = False
    g._reconcile_camera_stream(now=2.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_ACTIVE_FPS


def test_start_publisher_without_frame_file(tmp_path, monkeypatch):
    """Boot straight into Sleep: listen anyway; publisher holds the dark JPEG."""
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "cam")
    monkeypatch.setattr(camera_stream, "_PID_FILE", tmp_path / "rtsp.pid")
    monkeypatch.setattr(camera_stream, "_FPS_FILE", tmp_path / "rtsp.fps")
    missing = tmp_path / "missing.jpg"
    monkeypatch.setattr(live_contracts, "camera_frame_file", lambda: missing)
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
    camera_stream._reset_live_view_for_tests()
    camera_stream.set_publish_fps(camera_stream.RTSP_SLEEP_FPS)
    camera_stream.set_enabled(True)
    camera_stream.start_publisher()
    assert cmds, "publisher must start with no prior JPEG"
    assert cmds[-1][cmds[-1].index("--fps") + 1] == "0.2"
    camera_stream.stop_publisher()


def test_sleep_to_awake_resumes_active_fps_and_grab(tmp_path, monkeypatch):
    g, grabs = _g_sleep(tmp_path, monkeypatch)
    g._reconcile_camera_stream(now=1.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_SLEEP_FPS
    g.state = SimpleNamespace(current=State.IDLE)
    g._statue_camera_due = lambda now=None: True
    g._reconcile_camera_stream(now=2.0)
    assert camera_stream.publish_fps() == camera_stream.RTSP_ACTIVE_FPS
    assert grabs == [1]


class _PartialRecv:
    """TCP stand-in: at most one byte per recv, so short reads are forced."""

    def __init__(self, data: bytes):
        self._buf = bytearray(data)

    def settimeout(self, _t):
        return None

    def recv(self, n, flags=0):
        if not self._buf:
            return b""
        if flags & socket.MSG_PEEK:
            return bytes(self._buf[:1])
        take = min(1, max(0, int(n)), len(self._buf))
        out = bytes(self._buf[:take])
        del self._buf[:take]
        return out


def test_concurrent_hold_encodes_dark_once(tmp_path, monkeypatch):
    """Two RTSP clients entering Sleep hold must encode the dark frame once."""
    rtsp_publisher.reset_hold_for_tests()
    barrier = threading.Barrier(2)
    orig_read = rtsp_publisher._read_jpeg_file
    orig_dark = rtsp_publisher.dark_frame_jpeg

    def gated(path):
        barrier.wait(timeout=2)
        return orig_read(path)

    def slow_dark():
        time.sleep(0.05)
        return orig_dark()

    monkeypatch.setattr(rtsp_publisher, "_read_jpeg_file", gated)
    monkeypatch.setattr(rtsp_publisher, "dark_frame_jpeg", slow_dark)
    p = tmp_path / "missing.jpg"
    out: list[bytes | None] = [None, None]

    def worker(i: int):
        out[i] = rtsp_publisher.load_stream_jpeg(p, hold=True)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(2)
        assert not t.is_alive()
    dark = rtsp_publisher.dark_frame_jpeg()
    assert out[0] == out[1] == dark
    assert rtsp_publisher.dark_frame_encode_count() == 1


def test_recv_exact_loops_across_short_reads():
    sock = _PartialRecv(b"ABCDEF")
    assert rtsp_publisher.recv_exact(sock, 4) == b"ABCD"
    assert rtsp_publisher.recv_exact(sock, 2) == b"EF"
    assert rtsp_publisher.recv_exact(sock, 3) == b""


def test_rtcp_drain_tolerates_partial_tcp_reads(tmp_path):
    """A short recv of the $ header must not leave RTCP bytes for RTSP parse."""
    rtsp_publisher.reset_hold_for_tests()
    payload = b"hello"
    leftover = b"OPTIONS leftover"
    framed = (
        b"$" + bytes([1]) + struct.pack("!H", len(payload)) + payload + leftover
    )
    sock = _PartialRecv(framed)
    args = argparse.Namespace(
        fps=5, fps_file="", frame=str(tmp_path / "missing.jpg"))
    sess = rtsp_publisher.RtspSession()
    sess.streaming = True
    rtsp_publisher._pump_one(
        sock, None, sess, ("127.0.0.1", 0), args, threading.Event())
    assert bytes(sock._buf) == leftover

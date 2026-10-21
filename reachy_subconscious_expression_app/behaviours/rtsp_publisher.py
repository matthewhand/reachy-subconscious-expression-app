"""In-repo RTSP server for the latest camera JPEG.

Launched as ``python -m reachy_subconscious_expression_app.behaviours.rtsp_publisher``
so the guardian never consults PATH ``ffmpeg`` (issue #116: a local shim was
swallowing ``-framerate`` and hardcoding 5 fps).

Honours ``--fps`` and a live ``--fps-file`` (0.2 fps hold in Sleep, 1 fps
in Statue, 5 fps awake). Sleep re-sends the last live JPEG held in memory
(or one cached dark frame encoded once); no camera poll and no re-encode
until the fps file leaves the Sleep rate. Same listen URL as before:
``rtsp://<host>:8554/live``. RTP JPEG is only sent after PLAY — no clients
means listen-only. PLAY sends a frame immediately so a 5 s Sleep keepalive
still beats a typical ffmpeg / Home Assistant 5 s ``stimeout``.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import struct
import threading
import time
from pathlib import Path

log = logging.getLogger("rtsp_publisher")

DEFAULT_PORT = 8554
DEFAULT_PATH = "live"
DEFAULT_FPS = 5
MIN_FPS = 0.2
MAX_FPS = 15.0
RTP_PT_JPEG = 26
RTP_CLOCK = 90000
RTP_MTU = 1400

# Last live JPEG snapshotted for Sleep hold. Cleared only by tests.
_held_jpeg: bytes | None = None
_dark_jpeg: bytes | None = None
_dark_encode_count = 0
_hold_lock = threading.RLock()

# Minimal 8×8 grayscale JPEG used when Sleep starts with no prior frame.
# Materialized once via :func:`dark_frame_jpeg`.
_DARK_JPEG_TEMPLATE = bytes.fromhex(
    "ffd8"
    "ffe000104a46494600010100000100010000"
    "ffdb004300"
    + ("00" * 64)
    + "ffc0000b080008000801011100"
    "ffc4001f000001050101010101010000000000000000"
    "000102030405060708090a0b"
    "ffc4001f100001050101010101010000000000000000"
    "0102030405060708090a0b"
    "ffda0008010100003f00"
    "00"
    "ffd9"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Reachy JPEG RTSP publisher")
    p.add_argument("--frame", required=True, help="path to the latest JPEG")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--path", default=DEFAULT_PATH)
    p.add_argument("--fps", type=float, default=DEFAULT_FPS)
    p.add_argument("--fps-file", default="", help="live fps override file")
    return p.parse_args(argv)


def read_fps(path: Path | str | None, fallback: float = DEFAULT_FPS) -> float:
    """Read a live fps file. Invalid / missing → ``fallback`` (clamped 0.2–15).

    ``0.2`` is Sleep keepalive (5 s). ``<= 0`` clamps to 1 so existing
    callers that pass 0 still get a 1 s interval.
    """
    fb = _clamp_fps(fallback)
    if not path:
        return fb
    try:
        raw = Path(path).read_text(encoding="ascii").strip()
        return _clamp_fps(float(raw))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return fb


def _clamp_fps(fps) -> float:
    try:
        fps = float(fps)
    except (TypeError, ValueError):
        fps = float(DEFAULT_FPS)
    if fps != fps:
        fps = float(DEFAULT_FPS)
    if fps <= 0:
        fps = 1.0
    return max(MIN_FPS, min(MAX_FPS, fps))


def frame_interval(fps) -> float:
    return 1.0 / float(_clamp_fps(fps))


def reset_hold_for_tests() -> None:
    """Drop the in-memory hold and dark-frame cache (unit tests only)."""
    global _held_jpeg, _dark_jpeg, _dark_encode_count
    with _hold_lock:
        _held_jpeg = None
        _dark_jpeg = None
        _dark_encode_count = 0


def dark_frame_encode_count() -> int:
    with _hold_lock:
        return _dark_encode_count


def dark_frame_jpeg() -> bytes:
    """One cached dark JPEG, encoded once (issue #129 boot-into-Sleep)."""
    global _dark_jpeg, _dark_encode_count
    with _hold_lock:
        if _dark_jpeg is not None:
            return _dark_jpeg
        _dark_jpeg = _DARK_JPEG_TEMPLATE
        _dark_encode_count += 1
        return _dark_jpeg


def _read_jpeg_file(path: Path | str) -> bytes:
    try:
        data = Path(path).read_bytes()
    except OSError:
        return b""
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        return data
    return b""


def load_stream_jpeg(path: Path | str, hold: bool = False) -> bytes:
    """Return the JPEG to publish this tick.

    ``hold=True`` (Sleep, fps < 1): re-send the last live JPEG already
    in memory. Snapshot a leftover file once if we have never seen a
    frame; otherwise use the cached dark frame. Does not re-read after
    the snapshot and does not re-encode.

    ``hold=False``: read the live file and remember it for a later hold.
    """
    global _held_jpeg
    with _hold_lock:
        if hold and _held_jpeg is not None:
            return _held_jpeg
    jpeg = _read_jpeg_file(path)
    with _hold_lock:
        if jpeg:
            _held_jpeg = jpeg
            return jpeg
        if hold:
            if _held_jpeg is not None:
                return _held_jpeg
            _held_jpeg = dark_frame_jpeg()
            return _held_jpeg
        return _held_jpeg or b""


def _sdp(host: str, path: str) -> str:
    control = f"rtsp://{host}/{path}/track1"
    return (
        "v=0\r\n"
        f"o=- 0 0 IN IP4 {host}\r\n"
        "s=Reachy camera\r\n"
        "t=0 0\r\n"
        f"m=video 0 RTP/AVP {RTP_PT_JPEG}\r\n"
        f"c=IN IP4 {host}\r\n"
        f"a=rtpmap:{RTP_PT_JPEG} JPEG/90000\r\n"
        f"a=control:{control}\r\n"
    )


class RtspSession:
    """One client session. Streaming starts only after PLAY."""

    def __init__(self, path: str = DEFAULT_PATH, host: str = "0.0.0.0"):
        self.path = (path or DEFAULT_PATH).strip("/") or DEFAULT_PATH
        self.host = host or "0.0.0.0"
        self.session_id = f"{os.getpid():08x}{id(self) & 0xFFFF:04x}"
        self.streaming = False
        self.interleaved = True
        self.rtp_channel = 0
        self.client_rtp: tuple[str, int] | None = None
        self._seq = 0
        self._ts = 0
        self._ssrc = os.getpid() & 0xFFFFFFFF

    def handle(self, method: str, uri: str, headers: dict[str, str]
               ) -> tuple[int, dict[str, str], str]:
        method = (method or "").upper()
        if method == "OPTIONS":
            return 200, {
                "Public": "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER",
            }, ""
        if method == "DESCRIBE":
            body = _sdp(self.host, self.path)
            return 200, {
                "Content-Type": "application/sdp",
                "Content-Base": f"rtsp://{self.host}/{self.path}/",
            }, body
        if method == "SETUP":
            return self._setup(headers)
        if method == "PLAY":
            self.streaming = True
            return 200, {
                "Session": self.session_id,
                "Range": "npt=0.000-",
                "RTP-Info": (
                    f"url=rtsp://{self.host}/{self.path}/track1;"
                    f"seq={self._seq};rtptime={self._ts}"
                ),
            }, ""
        if method == "TEARDOWN":
            self.streaming = False
            return 200, {"Session": self.session_id}, ""
        if method in ("GET_PARAMETER", "SET_PARAMETER"):
            return 200, {"Session": self.session_id}, ""
        return 405, {}, ""

    def _setup(self, headers: dict[str, str]) -> tuple[int, dict[str, str], str]:
        transport = headers.get("Transport") or headers.get("transport") or ""
        if "TCP" in transport.upper() or "interleaved" in transport.lower():
            self.interleaved = True
            ch = 0
            if "interleaved=" in transport:
                try:
                    part = transport.split("interleaved=", 1)[1]
                    ch = int(part.split("-", 1)[0].split(";", 1)[0])
                except (TypeError, ValueError):
                    ch = 0
            self.rtp_channel = ch
            reply = f"RTP/AVP/TCP;unicast;interleaved={ch}-{ch + 1}"
        elif "client_port=" in transport:
            self.interleaved = False
            try:
                part = transport.split("client_port=", 1)[1]
                port = int(part.split("-", 1)[0].split(";", 1)[0])
            except (TypeError, ValueError):
                return 461, {}, ""
            self.client_rtp = ("", port)
            reply = f"RTP/AVP;unicast;client_port={port}-{port + 1}"
        else:
            # Force TCP so Home Assistant / ffmpeg retry interleaved.
            return 461, {}, ""
        return 200, {
            "Transport": reply,
            "Session": self.session_id,
        }, ""

    def next_packets(self, jpeg: bytes) -> list[bytes]:
        packets = jpeg_rtp_packets(
            jpeg, seq=self._seq, timestamp=self._ts, ssrc=self._ssrc)
        self._seq = (self._seq + len(packets)) & 0xFFFF
        return packets

    def advance_clock(self, fps) -> None:
        self._ts = (self._ts + int(RTP_CLOCK / _clamp_fps(fps))) & 0xFFFFFFFF


def jpeg_rtp_packets(jpeg: bytes, *, seq: int, timestamp: int,
                     ssrc: int) -> list[bytes]:
    """RFC 2435 JPEG-over-RTP packets. Empty list if the JPEG is unusable."""
    if not jpeg or len(jpeg) < 4 or jpeg[:2] != b"\xff\xd8":
        return []
    width, height, qtables, scan = _parse_jpeg(jpeg)
    if width <= 0 or height <= 0 or not scan:
        return []
    type_ = 1  # 4:2:0-ish; players accept this for grayscale too
    q = 255 if qtables else 80
    header = bytes([
        0,
        0, 0, 0,  # fragment offset filled per packet
        type_,
        q,
        max(1, min(255, (width + 7) // 8)),
        max(1, min(255, (height + 7) // 8)),
    ])
    if qtables:
        qt_hdr = struct.pack("!BBH", 0, 0, len(qtables)) + qtables
    else:
        qt_hdr = b""
    payload = scan
    packets: list[bytes] = []
    offset = 0
    first = True
    seq_n = seq & 0xFFFF
    while offset < len(payload):
        room = RTP_MTU - 12 - 8
        chunk_prefix = b""
        if first and qt_hdr:
            room -= len(qt_hdr)
            chunk_prefix = qt_hdr
            first = False
        take = max(1, min(room, len(payload) - offset))
        last = (offset + take) >= len(payload)
        hdr = bytearray(header)
        hdr[1:4] = struct.pack("!I", offset)[1:]
        body = bytes(hdr) + chunk_prefix + payload[offset:offset + take]
        packets.append(_rtp_header(seq_n, timestamp, ssrc, marker=last) + body)
        seq_n = (seq_n + 1) & 0xFFFF
        offset += take
    return packets


def _rtp_header(seq: int, timestamp: int, ssrc: int, *, marker: bool) -> bytes:
    b1 = 0x80
    b2 = RTP_PT_JPEG | (0x80 if marker else 0x00)
    return struct.pack("!BBHII", b1, b2, seq & 0xFFFF, timestamp & 0xFFFFFFFF,
                       ssrc & 0xFFFFFFFF)


def _parse_jpeg(data: bytes) -> tuple[int, int, bytes, bytes]:
    """Return (width, height, concatenated DQT tables, entropy scan)."""
    i = 2
    width = height = 0
    tables = bytearray()
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xD9:  # EOI
            break
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xDA:  # SOS
            seglen = int.from_bytes(data[i + 2:i + 4], "big")
            start = i + 2 + seglen
            end = n
            if data.endswith(b"\xff\xd9"):
                end = n - 2
            return width, height, bytes(tables), data[start:end]
        seglen = int.from_bytes(data[i + 2:i + 4], "big")
        if seglen < 2 or i + 2 + seglen > n:
            break
        payload = data[i + 4:i + 2 + seglen]
        if marker == 0xC0 and len(payload) >= 6:  # SOF0
            height = int.from_bytes(payload[1:3], "big")
            width = int.from_bytes(payload[3:5], "big")
        elif marker == 0xDB:  # DQT
            # Drop the 1-byte Pq/Tq; keep the 64-byte table(s).
            j = 0
            while j + 65 <= len(payload):
                tables.extend(payload[j + 1:j + 65])
                j += 65
        i += 2 + seglen
    return width, height, bytes(tables), b""


def _read_request(sock: socket.socket) -> tuple[str, str, dict[str, str]] | None:
    buf = b""
    sock.settimeout(30.0)
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf += chunk
        if len(buf) > 64_000:
            return None
    head, _rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("ascii", "replace").split("\r\n")
    if not lines:
        return None
    parts = lines[0].split()
    if len(parts) < 2:
        return None
    method, uri = parts[0], parts[1]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers[k.strip()] = v.strip()
    return method, uri, headers


def _send_response(sock: socket.socket, cseq: str, code: int,
                   headers: dict[str, str], body: str) -> None:
    reason = {200: "OK", 405: "Method Not Allowed",
              461: "Unsupported Transport"}.get(code, "OK")
    lines = [f"RTSP/1.0 {code} {reason}", f"CSeq: {cseq}"]
    payload = body.encode("ascii") if body else b""
    if payload:
        headers = dict(headers)
        headers["Content-Length"] = str(len(payload))
    for k, v in headers.items():
        lines.append(f"{k}: {v}")
    lines.append("")
    lines.append("")
    sock.sendall("\r\n".join(lines).encode("ascii") + payload)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read ``n`` bytes. TCP may return a short read; loop until full or EOF.

    A single ``recv(4)`` / ``recv(payload)`` on an interleaved RTCP frame
    can leave leftover bytes that the next RTSP parse treats as a request
    and drops the Home Assistant session (issue #118 / #129).
    """
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _send_interleaved(sock: socket.socket, channel: int, packet: bytes) -> None:
    sock.sendall(b"$" + bytes([channel & 0xFF]) + struct.pack("!H", len(packet))
                 + packet)


def _client_loop(sock: socket.socket, addr, args: argparse.Namespace,
                 stop: threading.Event) -> None:
    sess = RtspSession(path=args.path, host=args.host or "0.0.0.0")
    udp: socket.socket | None = None
    try:
        while not stop.is_set():
            if sess.streaming:
                _pump_one(sock, udp, sess, addr, args, stop)
                continue
            try:
                req = _read_request(sock)
            except TimeoutError:
                continue
            except OSError:
                return
            if req is None:
                return
            method, uri, headers = req
            cseq = headers.get("CSeq") or headers.get("Cseq") or "0"
            code, rh, body = sess.handle(method, uri, headers)
            if (not sess.interleaved) and sess.client_rtp:
                peer = addr[0] if addr else "127.0.0.1"
                sess.client_rtp = (peer, sess.client_rtp[1])
                if udp is None:
                    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                _send_response(sock, cseq, code, rh, body)
            except OSError:
                return
            if method.upper() == "TEARDOWN":
                return
    finally:
        if udp is not None:
            try:
                udp.close()
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass


def _pump_one(sock: socket.socket, udp: socket.socket | None,
              sess: RtspSession, addr, args: argparse.Namespace,
              stop: threading.Event) -> None:
    fps = read_fps(args.fps_file, fallback=args.fps)
    interval = frame_interval(fps)
    # fps < 1 is the Sleep keepalive signal: hold last JPEG, no re-read.
    jpeg = load_stream_jpeg(args.frame, hold=fps < 1)
    if jpeg and sess.streaming:
        for pkt in sess.next_packets(jpeg):
            if stop.is_set() or not sess.streaming:
                break
            try:
                if sess.interleaved:
                    _send_interleaved(sock, sess.rtp_channel, pkt)
                elif udp is not None and sess.client_rtp and sess.client_rtp[0]:
                    udp.sendto(pkt, sess.client_rtp)
            except OSError:
                sess.streaming = False
                return
        sess.advance_clock(fps)
    # Peek for TEARDOWN / next RTSP request without blocking the fps cadence.
    sock.settimeout(interval)
    try:
        peeked = sock.recv(1, socket.MSG_PEEK)
    except TimeoutError:
        return
    except OSError:
        sess.streaming = False
        return
    if not peeked:
        sess.streaming = False
        return
    if peeked == b"$":
        # Interleaved keep-alive / RTCP — drain one framed packet.
        try:
            sock.settimeout(0.2)
            hdr = recv_exact(sock, 4)
            if len(hdr) == 4:
                recv_exact(sock, int.from_bytes(hdr[2:4], "big"))
        except OSError:
            pass
        return
    req = _read_request(sock)
    if req is None:
        sess.streaming = False
        return
    method, uri, headers = req
    cseq = headers.get("CSeq") or headers.get("Cseq") or "0"
    code, rh, body = sess.handle(method, uri, headers)
    try:
        _send_response(sock, cseq, code, rh, body)
    except OSError:
        sess.streaming = False


def serve(args: argparse.Namespace, stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((args.host, int(args.port)))
    sock.listen(8)
    sock.settimeout(1.0)
    log.info("rtsp_publisher listen %s:%s/%s fps=%s file=%s",
             args.host, args.port, args.path, args.fps, args.frame)
    try:
        while not stop.is_set():
            try:
                client, addr = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(
                target=_client_loop, args=(client, addr, args, stop),
                daemon=True,
            ).start()
    finally:
        try:
            sock.close()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    args = parse_args(argv)
    serve(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

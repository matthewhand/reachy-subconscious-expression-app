"""Pipecat mic Opus encode in a child process (``REACHY_PIPECAT_OPUS_PROC``).

The mic send thread (#213) still sent only 1.6-4.0 s of every 5 s live (#215)
while the guardian process was busy: pacing and encode share the guardian's
GIL. With ``REACHY_PIPECAT_OPUS_PROC=1`` the 20 ms Opus encode runs in a child
``python -m ...opus_proc`` process; the send thread writes PCM to its stdin
and reads encoded packets back from its stdout (blocking pipe I/O releases
the GIL). Pacing stays in the send thread: it is a sleep, not CPU, and moving
it would put a second clock between the reader and aiortc.

Default off. A bad flag raises. The child is started from ``FoldedApp.run``
before the robot connection opens; if it is missing, dies, or stalls, encode
raises -- there is no fallback to the inline encoder.
"""

from __future__ import annotations

import logging
import os
import select
import struct
import subprocess
import sys
import threading
from typing import Any, List, Optional, Tuple

log = logging.getLogger("conversation.opus_proc")

ENV = "REACHY_PIPECAT_OPUS_PROC"
REPLY_TIMEOUT_S = 1.0
STARTUP_TIMEOUT_S = 30.0  # child imports aiortc/av: seconds on the Pi
_REQ = struct.Struct("<cqiI")   # op, pts, sample_rate, nbytes
_REP = struct.Struct("<qI")     # ts (-1 = None), packet count
_LEN = struct.Struct("<I")


def enabled() -> bool:
    raw = os.environ.get(ENV, "").strip()
    if raw in ("", "0"):
        return False
    if raw == "1":
        return True
    raise ValueError(f"{ENV}={raw!r}: expected '0' or '1'")


def _read_exact(fd: int, n: int, timeout: Optional[float]) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        if timeout is not None:
            r, _, _ = select.select([fd], [], [], timeout)
            if not r:
                raise TimeoutError(f"no reply within {timeout:.1f}s")
        chunk = os.read(fd, n - len(buf))
        if not chunk:
            raise EOFError("pipe closed")
        buf += chunk
    return bytes(buf)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


class OpusEncoderProcess:
    """Same ``encode(frame) -> (payloads, ts)`` contract as aiortc's OpusEncoder."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    @property
    def pid(self) -> int:
        return self._proc.pid if self._proc else 0

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, "-m", __name__], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, bufsize=0)
        # round trip: the child imported aiortc and answers (slow import)
        self._call(_REQ.pack(b"R", 0, 0, 0), timeout=STARTUP_TIMEOUT_S)

    def _call(self, req: bytes, payload: bytes = b"",
              timeout: float = REPLY_TIMEOUT_S) -> Tuple[List[bytes], Optional[int]]:
        p = self._proc
        if p is None:
            raise RuntimeError("opus encoder process not started")
        with self._lock:
            try:
                _write_all(p.stdin.fileno(), req + payload)
                ts, n = _REP.unpack(_read_exact(p.stdout.fileno(), _REP.size, timeout))
                out = []
                for _ in range(n):
                    (ln,) = _LEN.unpack(_read_exact(p.stdout.fileno(), _LEN.size, timeout))
                    out.append(_read_exact(p.stdout.fileno(), ln, timeout))
            except (OSError, EOFError, TimeoutError, struct.error) as e:
                raise RuntimeError(
                    f"opus encoder process (pid {p.pid}, rc {p.poll()}) failed: {e!r}") from e
        return out, (None if ts < 0 else ts)

    def reset(self) -> None:
        """Fresh encoder state for a new mic track (first-packet pts, resampler)."""
        self._call(_REQ.pack(b"R", 0, 0, 0))

    def encode(self, frame: Any) -> Tuple[List[bytes], Optional[int]]:
        if frame.format.name != "s16" or frame.layout.name != "mono":
            raise ValueError(f"opus child expects s16 mono, got {frame.format.name}/{frame.layout.name}")
        pcm = frame.to_ndarray().tobytes()
        return self._call(_REQ.pack(b"E", frame.pts or 0, frame.sample_rate, len(pcm)), pcm)

    def stop(self, timeout: float = 2.0) -> None:
        p = self._proc
        if p is None:
            return
        try:
            p.stdin.close()
            p.wait(timeout)
        except Exception:
            p.kill()
            p.wait()
        log.info("pipecat mic: opus encoder process stopped (pid %d rc %s)", p.pid, p.returncode)


_active: Optional[OpusEncoderProcess] = None


def get_active() -> Optional[OpusEncoderProcess]:
    return _active


def install_from_env() -> Optional[OpusEncoderProcess]:
    """FoldedApp.run hook: start the child when the flag is on (raises if not)."""
    global _active
    if not enabled():
        log.info("pipecat mic: opus encoder process off (%s unset/0)", ENV)
        return None
    enc = OpusEncoderProcess()
    enc.start()
    _active = enc
    log.info("pipecat mic: opus encoder process started (pid %d, %s=1)", enc.pid, ENV)
    return enc


def uninstall() -> None:
    global _active
    enc, _active = _active, None
    if enc is not None:
        enc.stop()


def encoder_for_track() -> Optional[OpusEncoderProcess]:
    """Encoder for a new mic track: the child (reset) when on, None when off."""
    if not enabled():
        return None
    enc = _active
    if enc is None or not enc.alive():
        raise RuntimeError(f"{ENV}=1 but the opus encoder process is not started/alive")
    enc.reset()
    return enc


def _child_main() -> int:
    import fractions
    import numpy as np
    from aiortc.codecs.opus import OpusEncoder
    from av import AudioFrame

    rfd, out = sys.stdin.buffer.fileno(), sys.stdout.buffer
    from reachy_subconscious_expression_app.conversation import mic_send_tuning as _mst
    tuning = _mst.settings()  # same env as the parent: same encoder as inline

    def new():
        return OpusEncoder() if tuning.is_default_encoder() else _mst.new_encoder(tuning)

    enc = new()
    while True:
        try:
            op, pts, rate, nbytes = _REQ.unpack(_read_exact(rfd, _REQ.size, None))
        except EOFError:
            return 0
        if op == b"R":
            enc = new()
            out.write(_REP.pack(-1, 0))
            out.flush()
            continue
        if op != b"E":
            raise ValueError(f"opus child: unknown op {op!r}")  # exits -> parent raises
        pcm = np.frombuffer(_read_exact(rfd, nbytes, None), dtype=np.int16).reshape(1, -1)
        f = AudioFrame.from_ndarray(pcm, format="s16", layout="mono")
        f.sample_rate = rate
        f.pts = pts
        f.time_base = fractions.Fraction(1, rate)
        payloads, ts = enc.encode(f)
        out.write(_REP.pack(-1 if ts is None else ts, len(payloads))
                  + b"".join(_LEN.pack(len(p)) + p for p in payloads))
        out.flush()


if __name__ == "__main__":
    sys.exit(_child_main())

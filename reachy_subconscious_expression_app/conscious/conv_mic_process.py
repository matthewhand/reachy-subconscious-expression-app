"""Run the conv mic source in a separate process (#209, flag default off).

conv_mic_pump moved the blocking GStreamer pull onto a reader thread, which
keeps the asyncio loop from parking in C, but that thread still competes with
the loop for the GIL (py-spy r207/r208: ~200-280 samples per run in
get_sample). With ``REACHY_CONV_MIC_PROCESS=1`` the source runs in a spawned
child process instead. Frames come back over a one-way pipe that the conv
loop watches with ``loop.add_reader``, so the guardian runs no mic reader
thread at all.

The source is ``REACHY_CONV_MIC_PROCESS_SOURCE=module:factory``. The factory
runs in the child and returns a zero-argument callable that gives one
float32 ``(n, channels)`` frame, or ``None`` when nothing is ready. No
production source ships yet. The robot mic is an in-process GStreamer
alsasrc whose webrtcdsp echo canceller shares a pipeline with playback.
A child capture needs its own ALSA path (dsnoop) and AEC plan, so it is
deliberately not enabled. No fallback: a bad flag, a missing source or a
dead child raises.
"""

from __future__ import annotations

import asyncio
import collections
import importlib
import logging
import multiprocessing
import os
import struct
import time
from typing import Any, Callable, Deque, Optional

import numpy as np

log = logging.getLogger("conscious.conv_mic_process")

ENV = "REACHY_CONV_MIC_PROCESS"
SOURCE_ENV = "REACHY_CONV_MIC_PROCESS_SOURCE"
MIC_QUEUE_MAX = 50
_HDR = struct.Struct("<II")  # rows, cols; payload is float32 C-order


def enabled() -> bool:
    raw = os.environ.get(ENV, "").strip()
    if raw in ("", "0"):
        return False
    if raw == "1":
        return True
    raise ValueError(f"{ENV}={raw!r}: expected '0' or '1'")


def source_spec() -> str:
    spec = os.environ.get(SOURCE_ENV, "").strip()
    if not spec:
        raise ValueError(f"{ENV}=1 needs {SOURCE_ENV}=module:factory")
    mod, sep, attr = spec.partition(":")
    if not sep or not mod or not attr:
        raise ValueError(f"{SOURCE_ENV}={spec!r}: expected module:factory")
    return spec


def _resolve(spec: str) -> Callable[[], Callable[[], Any]]:
    mod, _, attr = spec.partition(":")
    return getattr(importlib.import_module(mod), attr)


def synthetic_source(rows: int = 320, cols: int = 2,
                     period_s: float = 0.02) -> Callable[[], np.ndarray]:
    """Deterministic test/bench source: frame k is filled with float(k)."""
    state = {"k": 0}

    def pull() -> np.ndarray:
        time.sleep(period_s)
        state["k"] += 1
        return np.full((rows, cols), float(state["k"]), dtype=np.float32)

    return pull


def encode(frame: Any) -> bytes:
    arr = np.ascontiguousarray(frame, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    if arr.ndim != 2:
        raise ValueError(f"conv mic frame must be 1-D or 2-D, got shape {arr.shape}")
    return _HDR.pack(*arr.shape) + arr.tobytes()


def decode(buf: bytes) -> np.ndarray:
    rows, cols = _HDR.unpack_from(buf)
    return np.frombuffer(buf, dtype=np.float32, offset=_HDR.size).reshape(rows, cols)


def _child_main(spec: str, conn: Any) -> None:
    pull = _resolve(spec)()  # any error exits the child non-zero -> parent raises
    while True:
        frame = pull()
        if frame is None:
            continue
        conn.send_bytes(encode(frame))


class ProcessMicPump:
    """Same get()/stop() surface as conv_mic_pump.MicPump, source in a child."""

    def __init__(self, spec: str, loop: asyncio.AbstractEventLoop, *,
                 maxsize: int = MIC_QUEUE_MAX) -> None:
        self._spec = spec
        self._loop = loop
        self._maxsize = maxsize
        self._frames: Deque[np.ndarray] = collections.deque()
        self._ready = asyncio.Event()
        self._proc: Optional[multiprocessing.process.BaseProcess] = None
        self._conn: Any = None
        self._fd: Optional[int] = None
        self._failed: Optional[str] = None
        self.dropped = 0
        self.errors = 0

    @property
    def child_pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    def start(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(duplex=False)
        self._proc = ctx.Process(target=_child_main, args=(self._spec, writer),
                                 name="conv-mic-process", daemon=True)
        self._proc.start()
        writer.close()
        self._conn = reader
        self._fd = reader.fileno()  # cached: fileno() raises once the conn closes
        self._loop.add_reader(self._fd, self._on_readable)
        log.info("conv mic: source process started pid=%s spec=%s",
                 self._proc.pid, self._spec)

    def _on_readable(self) -> None:
        try:
            while self._conn.poll():
                self._deliver(decode(self._conn.recv_bytes()))
        except (EOFError, OSError):
            self._fail()
        except (ValueError, struct.error) as exc:  # malformed frame: loud, not skipped
            self._fail(f"bad frame: {exc}")

    def _fail(self, why: str = "") -> None:
        if self._fd is not None:
            self._loop.remove_reader(self._fd)
        proc = self._proc
        if proc is not None:
            proc.join(1.0)
        code = proc.exitcode if proc is not None else None
        self._failed = (f"conv mic process exited (exitcode={code}, spec={self._spec})"
                        + (f" {why}" if why else ""))
        log.error("%s", self._failed)
        self._ready.set()

    def _deliver(self, frame: np.ndarray) -> None:
        if len(self._frames) >= self._maxsize:
            self._frames.popleft()
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 50 == 0:
                log.warning("conv mic queue full: dropped %d oldest frame(s)",
                            self.dropped)
        self._frames.append(frame)
        self._ready.set()

    async def get(self, timeout: float) -> Optional[np.ndarray]:
        """Single consumer only (the conv record loop), same contract as MicPump."""
        if not self._frames:
            if self._failed:
                raise RuntimeError(self._failed)
            self._ready.clear()
            try:
                await asyncio.wait_for(self._ready.wait(), timeout)
            except asyncio.TimeoutError:
                return None
        if not self._frames:
            if self._failed:
                raise RuntimeError(self._failed)
            return None
        return self._frames.popleft()

    def stop(self, timeout: float = 1.0) -> None:
        if self._conn is not None:
            if self._failed is None:
                if self._fd is not None:
                    self._loop.remove_reader(self._fd)
            self._conn.close()
        proc = self._proc
        if proc is not None and proc.is_alive():
            proc.terminate()
            proc.join(timeout)
            if proc.is_alive():
                log.error("conv mic process pid=%s did not stop; killing", proc.pid)
                proc.kill()
                proc.join(timeout)

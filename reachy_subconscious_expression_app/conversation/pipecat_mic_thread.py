"""Pipecat mic send off the main asyncio loop (#213).

With ``REACHY_PIPECAT_MIC_THREAD=1`` the Pipecat mic track's pacing and Opus
encode run on a dedicated thread with its own asyncio loop (the existing
``PacedPcmTrack`` logic, unchanged). Live mic chunks are fed straight from
the conv mic reader thread (``reader_tap``), so a stalled main loop no
longer gates or drops Pipecat mic frames. The main loop's aiortc ``recv()``
only pops packets that are already encoded, through a thread-safe handoff.

The wake / conv pre-roll still comes from ``PipecatClient`` (``feed`` and
``_mark_ready``) through ``ThreadedMicSender.input``; once the sender is
``live`` the reader thread owns the live feed and ``feed`` stops queuing.

Default off. A bad flag raises; a failure in the send thread is logged and
re-raised from ``recv()`` (no fallback to the inline track).
"""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import threading
from typing import Any, Callable, Optional

import numpy as np

log = logging.getLogger("conversation.pipecat_mic_thread")

ENV = "REACHY_PIPECAT_MIC_THREAD"
THREAD_NAME = "pipecat-mic-send"
INJECT_CONSUMER = "pipecat-thread"
MAX_READY = 250   # 5 s of 20 ms packets waiting for a stalled main loop
INPUT_MAX = 500   # 10 s of 20 ms chunks waiting for the send thread


def enabled() -> bool:
    raw = os.environ.get(ENV, "").strip()
    if raw in ("", "0"):
        return False
    if raw == "1":
        return True
    raise ValueError(f"{ENV}={raw!r}: expected '0' or '1'")


_active_lock = threading.Lock()
_active: Any = None


def set_active(sender: Any) -> None:
    global _active
    with _active_lock:
        _active = sender


def get_active() -> Any:
    with _active_lock:
        return _active


def to_pcm16k(rate: int, frame: Any) -> np.ndarray:
    """Same conversion as LocalPipeline.receive: channel 0, int16, 16 kHz."""
    arr = np.asarray(frame)
    if arr.ndim > 1:
        if arr.shape[0] in (1, 2) and arr.shape[1] > arr.shape[0]:
            arr = arr[0]
        else:
            arr = arr[..., 0]
    if np.issubdtype(arr.dtype, np.floating):
        arr = np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)
    else:
        arr = np.asarray(arr, dtype=np.int16)
    if rate == 16000:
        return arr
    if rate % 16000 == 0:
        return arr[:: rate // 16000]
    n = int(len(arr) * 16000 / rate)
    if n <= 0:
        return arr[:0]
    return np.interp(np.linspace(0, len(arr) - 1, n),
                     np.arange(len(arr)), arr).astype(np.int16)


def reader_tap(rate: int) -> Callable[[Any], None]:
    """Reader-thread hook for MicPump: feed the live sender directly."""
    from ..audio import mic_inject

    def tap(frame: Any) -> None:
        sender = get_active()
        if sender is None or not getattr(sender, "live", False):
            return
        pcm = to_pcm16k(rate, frame)
        if pcm.size == 0:
            return
        pcm = mic_inject.mix(INJECT_CONSUMER, pcm)  # test-only, off by default
        sender.push(np.asarray(pcm, dtype=np.int16).tobytes())

    return tap


class _InputProxy:
    """Thread-safe ``put_nowait`` into the send thread's asyncio queue."""

    def __init__(self, sender: "ThreadedMicSender") -> None:
        self._s = sender

    def put_nowait(self, item: Any) -> None:
        loop = self._s._loop
        if loop is None:
            # Loud, not silent: feeding a sender that never started is a bug.
            raise RuntimeError("pipecat mic send thread not started")
        loop.call_soon_threadsafe(self._s._enqueue, item)

    def empty(self) -> bool:
        return True

    def get_nowait(self) -> Any:
        raise asyncio.QueueEmpty


class ThreadedMicSender:
    def __init__(self, make_pacer: Optional[Callable[[Any], Any]] = None) -> None:
        if make_pacer is None:
            from .pipecat_client import _new_mic_track
            make_pacer = _new_mic_track
        self._make_pacer = make_pacer
        self._ready: collections.deque = collections.deque()
        self._lock = threading.Lock()
        self._loop: Any = None
        self._q: Any = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._stopping = False
        self._error: Optional[BaseException] = None
        self._main_loop: Any = None
        self._main_event: Optional[asyncio.Event] = None
        self.input = _InputProxy(self)
        self._live = False
        # PipecatClient sets this to its own readiness so reconnects (which
        # clear _ready in many places) stop the reader-thread feed at once.
        self.live_fn: Optional[Callable[[], bool]] = None
        self.input_dropped = 0
        self.ready_dropped = 0

    @property
    def live(self) -> bool:
        if self._stopping:
            return False
        fn = self.live_fn
        return bool(fn()) if fn is not None else self._live

    @live.setter
    def live(self, value: bool) -> None:
        self._live = bool(value)

    # -- main loop side -------------------------------------------------
    def start(self) -> None:
        self._main_loop = asyncio.get_running_loop()
        self._main_event = asyncio.Event()
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
        self._thread.start()
        if not self._started.wait(5.0):
            raise RuntimeError("pipecat mic send thread did not start")
        if self._error is not None:
            raise RuntimeError("pipecat mic send thread failed") from self._error
        log.info("pipecat mic: send thread started (pacing + Opus off the main loop, %s=1)", ENV)

    async def recv(self) -> Any:
        ev = self._main_event
        while True:
            with self._lock:
                if self._ready:
                    return self._ready.popleft()
                ev.clear()
            if self._error is not None:
                raise RuntimeError("pipecat mic send thread failed") from self._error
            await ev.wait()

    def ready_count(self) -> int:
        with self._lock:
            return len(self._ready)

    def push(self, pcm: bytes) -> None:
        self.input.put_nowait(bytes(pcm))

    def stop(self, timeout: float = 2.0) -> None:
        self._stopping = True
        self.live = False
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
            if t.is_alive():
                log.error("pipecat mic send thread did not stop within %.1fs", timeout)
        log.info("pipecat mic: send thread stopped (input_dropped=%d ready_dropped=%d)",
                 self.input_dropped, self.ready_dropped)

    def thread_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def track(self) -> Any:
        """The aiortc track. Single consumer: recv() pops ready packets, so a
        second track on the same sender would split the stream."""
        if getattr(self, "_track_made", False):
            raise RuntimeError("pipecat mic sender is single consumer: track() already made")
        self._track_made = True
        """aiortc track whose recv() only pops already-encoded packets."""
        from aiortc import MediaStreamTrack

        sender = self

        class ReadyPacketTrack(MediaStreamTrack):
            kind = "audio"

            async def recv(self):
                return await sender.recv()

        return ReadyPacketTrack()

    # -- send thread side ----------------------------------------------
    def _enqueue(self, item: Any) -> None:
        q = self._q
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            q.get_nowait()
            q.put_nowait(item)
            self.input_dropped += 1
            if self.input_dropped == 1 or self.input_dropped % 50 == 0:
                log.warning("pipecat mic send thread: input full, dropped %d oldest chunk(s)",
                            self.input_dropped)

    def _publish(self, pkt: Any) -> None:
        with self._lock:
            if len(self._ready) >= MAX_READY:
                self._ready.popleft()
                self.ready_dropped += 1
                if self.ready_dropped == 1 or self.ready_dropped % 50 == 0:
                    log.warning("pipecat mic send thread: main loop not reading, "
                                "dropped %d oldest packet(s)", self.ready_dropped)
            self._ready.append(pkt)
        try:
            self._main_loop.call_soon_threadsafe(self._main_event.set)
        except RuntimeError:
            self._stopping = True

    def _fail(self, exc: BaseException) -> None:
        self._error = exc
        log.error("pipecat mic send thread failed: %r", exc, exc_info=exc)
        try:
            self._main_loop.call_soon_threadsafe(self._main_event.set)
        except RuntimeError:
            pass

    async def _pump(self) -> None:
        try:
            pacer = self._make_pacer(self._q)
            while not self._stopping:
                self._publish(await pacer.recv())
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # loud: surfaced to recv()
            self._fail(e)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self._q = asyncio.Queue(maxsize=INPUT_MAX)
            task = loop.create_task(self._pump())
        except BaseException as e:
            self._error = e
            self._started.set()
            loop.close()
            return
        self._started.set()
        try:
            loop.run_forever()
        finally:
            task.cancel()
            try:
                loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
            except RuntimeError:
                pass
            loop.close()

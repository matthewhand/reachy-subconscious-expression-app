"""Keep the blocking mic pull off the conv asyncio loop.

The stock ``reachy_mini_conversation_app`` ``LocalStream.record_loop`` calls
``robot.media.get_audio_sample()`` straight from the conv event loop. On the
robot that is GStreamer's ``appsink.try_pull_sample(20 ms)``: a synchronous C
call that parks the whole loop for up to 20 ms per pull. The loop then turns
roughly once per mic chunk, and asyncio's datagram transport drains the
aiortc/aioice UDP socket one datagram per turn. With ~50 inbound RTP packets a
second plus outbound pacing, the socket backlog grows by seconds, the Pipecat
server's RFC 7675 consent checks are answered later and later (measured 2.9 s,
7.2 s, 13.8 s, then never), and the server drops the peer connection ~30 s
after connect. Standalone clients don't have the blocking record loop, which
is why they hold the call.

The fix: for the folded conv session, swap ``LocalStream.record_loop`` for
:func:`nonblocking_record_loop`, which runs the pull on a dedicated reader
thread (GStreamer releases the GIL while it waits) and hands frames to the
loop through ``call_soon_threadsafe``. Installed and restored with the same
token seam as the other conv patches; the vendor package is never edited.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import threading
import time
from typing import Any, Callable, Deque, Optional

log = logging.getLogger("conscious.conv_mic_pump")

READER_THREAD_NAME = "conv-mic-reader"
# 50 chunks is ~1 s of mic at the 20 ms appsink cadence: enough slack for a
# busy loop turn, small enough that a stalled consumer can't build up latency.
MIC_QUEUE_MAX = 50
_ERROR_BACKOFF_S = 0.1
_EMPTY_BACKOFF_S = 0.005


class MicPump:
    """Pull mic frames on a reader thread and queue them for an asyncio loop."""

    def __init__(self, get_sample: Callable[[], Any],
                 loop: asyncio.AbstractEventLoop, *,
                 maxsize: int = MIC_QUEUE_MAX,
                 tap: Optional[Callable[[Any], None]] = None) -> None:
        self._get_sample = get_sample
        # #213: optional reader-thread consumer (Pipecat mic send thread).
        self._tap = tap
        self._loop = loop
        self._maxsize = maxsize
        self._frames: Deque[Any] = collections.deque()
        self._ready = asyncio.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.dropped = 0
        self.errors = 0

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=READER_THREAD_NAME, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                log.error("conv mic reader did not stop within %.1fs", timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                frame = self._get_sample()
            except Exception:
                self.errors += 1
                log.exception("conv mic pull failed (%d so far)", self.errors)
                self._stop.wait(_ERROR_BACKOFF_S)
                continue
            if frame is None:
                # GStreamer already waited up to 20 ms; only back off when the
                # media layer returned instantly (e.g. not recording yet).
                if time.monotonic() - started < 0.001:
                    self._stop.wait(_EMPTY_BACKOFF_S)
                continue
            if self._tap is not None:
                try:
                    self._tap(frame)
                except Exception:
                    self.errors += 1
                    log.exception("conv mic reader tap failed (%d so far)", self.errors)
            try:
                self._loop.call_soon_threadsafe(self._deliver, frame)
            except RuntimeError:
                return  # loop closed: the session is over

    def _deliver(self, frame: Any) -> None:
        """Runs on the loop thread."""
        if len(self._frames) >= self._maxsize:
            self._frames.popleft()
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 50 == 0:
                log.warning("conv mic queue full: dropped %d oldest frame(s)",
                            self.dropped)
        self._frames.append(frame)
        self._ready.set()

    async def get(self, timeout: float) -> Any:
        """Next frame, or ``None`` if none arrived within ``timeout``."""
        if not self._frames:
            self._ready.clear()
            try:
                await asyncio.wait_for(self._ready.wait(), timeout)
            except asyncio.TimeoutError:
                return None
        if not self._frames:
            return None
        return self._frames.popleft()


async def nonblocking_record_loop(self: Any) -> None:
    """Drop-in for ``LocalStream.record_loop`` that never blocks the loop."""
    media = self._robot.media
    rate = media.get_input_audio_samplerate()
    from . import conv_mic_process
    pump: Any
    if conv_mic_process.enabled():
        # #209: source in a child process; no reader thread in the guardian.
        pump = conv_mic_process.ProcessMicPump(
            conv_mic_process.source_spec(), asyncio.get_running_loop())
        pump.start()
    else:
        from ..conversation import pipecat_mic_thread
        tap = pipecat_mic_thread.reader_tap(rate) if pipecat_mic_thread.enabled() else None
        pump = MicPump(media.get_audio_sample, asyncio.get_running_loop(), tap=tap)
        pump.start()
        log.info("conv mic: reader thread started (%d Hz, loop thread=%s)",
                 rate, threading.current_thread().name)
    try:
        while not self._stop_event.is_set():
            frame = await pump.get(timeout=0.1)
            if frame is not None:
                await self.handler.receive((rate, frame))
    finally:
        pump.stop()
        log.info("conv mic: pump stopped (dropped=%d errors=%d)",
                 pump.dropped, pump.errors)


def install_nonblocking_mic(console_module: Any = None) -> tuple[Any, Any]:
    """Swap the stock record loop for this session; returns a restore token."""
    if console_module is None:
        from reachy_mini_conversation_app import console as console_module
    stream_cls = console_module.LocalStream
    original = stream_cls.record_loop
    stream_cls.record_loop = nonblocking_record_loop
    log.info("conv mic: installed non-blocking record loop")
    return stream_cls, original


def remove_nonblocking_mic(token: Optional[tuple[Any, Any]]) -> None:
    if token is None:
        return
    stream_cls, original = token
    stream_cls.record_loop = original

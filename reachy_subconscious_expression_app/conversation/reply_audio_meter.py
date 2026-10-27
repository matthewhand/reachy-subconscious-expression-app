"""Per-reply accounting of Pipecat reply audio on its way to the speaker.

One INFO line when a reply starts and one when it ends (no new remote PCM for
``gap_s``), with frame counts and seconds at each hop:

* ``received`` — PCM taken from the Pipecat client (remote TTS),
* ``queued``   — put on the conv output queue for ``play_loop``,
* ``written``  — handed to ``media.push_audio_sample`` (the speaker sink),
* ``skipped``  — dropped before the queue, by reason (asleep, stale turn, ...),
* ``drained``  — dropped from the queue or player (interrupt, barge, console
  clear), by reason.

Issue #221: the idle hold runs from the last *received* audio (writes never
extend it); while queued audio is still pending the reply stays open up to
``pending_stall_s``. ``close()`` ends a reply when the pump stops, and a
server ``bot-started-speaking`` boundary splits replies.

The end line is WARNING when nothing reached the speaker, so a silent reply is
visible in the journal instead of inferred. Counting only; no audio is kept.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

LOGGER_NAME = "conversation.reply_audio"
log = logging.getLogger(LOGGER_NAME)

DEFAULT_GAP_S = 0.6
DEFAULT_PENDING_STALL_S = 5.0
_PENDING_EPS_S = 0.005


class _Hop:
    __slots__ = ("frames", "seconds")

    def __init__(self) -> None:
        self.frames = 0
        self.seconds = 0.0

    def add(self, n_samples: int, sample_rate: int) -> None:
        self.frames += 1
        self.seconds += n_samples / float(sample_rate or 1)

    def __str__(self) -> str:
        return f"{self.frames} frames/{self.seconds:.2f}s"


class ReplyAudioMeter:
    def __init__(self, gap_s: float = DEFAULT_GAP_S,
                 pending_stall_s: float = DEFAULT_PENDING_STALL_S) -> None:
        self.gap_s = float(gap_s)
        self.pending_stall_s = float(pending_stall_s)
        self._lock = threading.Lock()
        self._count = 0
        self._open = False
        self._split_next = False
        self._reset()

    def _reset(self) -> None:
        self._start = 0.0
        self._last = 0.0
        self._first_write: Optional[float] = None
        self._last_write = 0.0
        self._rx, self._q, self._wr, self._skip = _Hop(), _Hop(), _Hop(), _Hop()
        self._drain = _Hop()
        self._skip_reasons: dict[str, int] = {}
        self._drain_reasons: dict[str, int] = {}

    @staticmethod
    def _t(now: Optional[float]) -> float:
        return time.monotonic() if now is None else now

    def _touch(self, t: float) -> None:
        if self._open and self._split_next:
            self._close_locked("server_boundary", t)
        self._split_next = False
        if not self._open:
            self._open = True
            self._count += 1
            self._reset()
            self._start = t
            log.info("pipecat reply #%d started", self._count)
        self._last = t

    def received(self, n_samples: int, sample_rate: int, now: Optional[float] = None) -> None:
        with self._lock:
            self._touch(self._t(now))
            self._rx.add(n_samples, sample_rate)

    def queued(self, n_samples: int, sample_rate: int, now: Optional[float] = None) -> None:
        with self._lock:
            if self._open:
                self._q.add(n_samples, sample_rate)

    def skipped(self, n_samples: int, sample_rate: int, reason: str,
                now: Optional[float] = None) -> None:
        with self._lock:
            if self._open:
                self._skip.add(n_samples, sample_rate)
                self._skip_reasons[reason] = self._skip_reasons.get(reason, 0) + 1

    def written(self, n_samples: int, sample_rate: int, now: Optional[float] = None) -> None:
        with self._lock:
            if not self._open:
                return
            t = self._t(now)
            if self._first_write is None:
                self._first_write = t
            self._wr.add(n_samples, sample_rate)
            self._last_write = max(self._last_write, t)

    def drained_item(self, item: object, reason: str) -> None:
        """Count one dropped output-queue item if it is ``(rate, pcm)`` audio."""
        if not (isinstance(item, tuple) and len(item) == 2
                and isinstance(item[0], int)):
            return
        pcm = item[1]
        shape = getattr(pcm, "shape", None)
        try:
            n = int(max(shape)) if shape else len(pcm)
        except Exception:
            return
        with self._lock:
            if self._open:
                self._drain.add(n, item[0])
                self._drain_reasons[reason] = self._drain_reasons.get(reason, 0) + 1

    def cleared(self, reason: str) -> None:
        """The player was flushed: whatever was still pending is dropped."""
        with self._lock:
            if not self._open:
                return
            pending = self._pending_s()
            # One flush is one drained "frame"; its length is what was pending.
            self._drain.frames += 1
            if pending > 0:
                self._drain.seconds += pending
            self._drain_reasons[reason] = self._drain_reasons.get(reason, 0) + 1

    def server_boundary(self) -> None:
        """The server started a new reply: the next received audio opens one."""
        with self._lock:
            if self._open:
                self._split_next = True

    def close(self, reason: str, now: Optional[float] = None) -> None:
        """End the open reply now (pump or stream stopped)."""
        with self._lock:
            self._split_next = False
            if self._open:
                self._close_locked(reason, self._t(now))

    def _pending_s(self) -> float:
        return self._q.seconds - self._wr.seconds - self._drain.seconds

    def poll(self, now: Optional[float] = None) -> None:
        """Close once nothing was received for ``gap_s`` and nothing is pending
        (or it has been pending for ``pending_stall_s``)."""
        with self._lock:
            if not self._open:
                return
            t = self._t(now)
            idle = t - self._last
            if idle < self.gap_s:
                return
            if self._pending_s() > _PENDING_EPS_S:
                if idle < self.pending_stall_s:
                    return
                self._close_locked("stall", t)
                return
            self._close_locked("idle", t)

    def _close_locked(self, closed_by: str, t: float) -> None:
        self._open = False
        reasons = ""
        if self._skip_reasons:
            reasons = " (" + ", ".join(
                f"{k}={v}" for k, v in sorted(self._skip_reasons.items())) + ")"
        first = ("n/a" if self._first_write is None
                 else f"{self._first_write - self._start:.2f}s")
        dreasons = ""
        if self._drain_reasons:
            dreasons = " (" + ", ".join(
                f"{k}={v}" for k, v in sorted(self._drain_reasons.items())) + ")"
        level = logging.INFO if self._wr.frames else logging.WARNING
        end = max(self._last, self._last_write)
        log.log(
            level,
            "pipecat reply #%d done: received=%s queued=%s written=%s "
            "skipped=%s%s first_write_after=%s span=%.2fs drained=%s%s "
            "left_in_queue=%.2fs closed_by=%s",
            self._count, self._rx, self._q, self._wr, self._skip, reasons,
            first, end - self._start, self._drain, dreasons,
            max(0.0, self._pending_s()), closed_by,
        )
        try:
            from ..core import obs_status
            obs_status.note_reply_done(self._last, self._rx.seconds,
                                       self._wr.seconds, self._skip.seconds)
        except Exception:
            pass


METER = ReplyAudioMeter()

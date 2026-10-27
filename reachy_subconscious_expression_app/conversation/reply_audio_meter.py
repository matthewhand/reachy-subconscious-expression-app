"""Per-reply accounting of Pipecat reply audio on its way to the speaker.

One INFO line when a reply starts and one when it ends (no new remote PCM for
``gap_s``), with frame counts and seconds at each hop:

* ``received`` — PCM taken from the Pipecat client (remote TTS),
* ``queued``   — put on the conv output queue for ``play_loop``,
* ``written``  — handed to ``media.push_audio_sample`` (the speaker sink),
* ``skipped``  — dropped before the queue, by reason (asleep, stale turn, ...),
* ``drained``  — queued but then dropped from the queue (interrupt, clear, ...),
* ``left_in_queue`` — queued and neither written nor drained when the reply closed.

A reply closes after ``gap_s`` without received or written audio, except that
while queued audio is still waiting for the speaker it stays open for up to
``pending_stall_s`` after the last write, so a slow play loop's late writes
are counted instead of lost. The end line is WARNING when nothing reached the
speaker or audio was left unwritten, so a short reply is visible in the
journal instead of inferred. Counting only; no audio is kept.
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
        self._reset()

    def _reset(self) -> None:
        self._start = 0.0
        self._last = 0.0
        self._first_write: Optional[float] = None
        self._rx, self._q, self._wr, self._skip = _Hop(), _Hop(), _Hop(), _Hop()
        self._drain = _Hop()
        self._skip_reasons: dict[str, int] = {}
        self._drain_reasons: dict[str, int] = {}

    @staticmethod
    def _t(now: Optional[float]) -> float:
        return time.monotonic() if now is None else now

    def _touch(self, t: float) -> None:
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

    def drained(self, n_samples: int, sample_rate: int, reason: str,
                now: Optional[float] = None) -> None:
        """A queued frame was dropped from the output queue before playback."""
        with self._lock:
            if self._open:
                self._drain.add(n_samples, sample_rate)
                self._drain_reasons[reason] = self._drain_reasons.get(reason, 0) + 1

    def drained_item(self, item, reason: str, now: Optional[float] = None) -> None:
        """Count a drained output-queue item if it is an ``(rate, samples)`` frame."""
        if not isinstance(item, tuple) or len(item) != 2:
            return
        rate, frame = item
        if not isinstance(rate, int) or rate <= 0:
            return
        shape = getattr(frame, "shape", None)
        try:
            n = max(shape) if shape else len(frame)
        except TypeError:
            return
        self.drained(int(n), rate, reason, now=now)

    def _pending_s(self) -> float:
        """Queued seconds not yet written or drained. Caller must hold ``_lock``."""
        return self._q.seconds - self._wr.seconds - self._drain.seconds

    def written(self, n_samples: int, sample_rate: int, now: Optional[float] = None) -> None:
        with self._lock:
            if not self._open:
                return
            t = self._t(now)
            if self._first_write is None:
                self._first_write = t
            self._wr.add(n_samples, sample_rate)
            self._last = max(self._last, t)

    def poll(self, now: Optional[float] = None) -> None:
        """Close the open reply once no audio moved for ``gap_s``."""
        with self._lock:
            if not self._open:
                return
            idle = self._t(now) - self._last
            if idle < self.gap_s:
                return
            pending_s = self._pending_s()
            if pending_s > _PENDING_EPS_S and idle < self.pending_stall_s:
                return  # queued audio still waiting for the speaker
            self._open = False
            unwritten = _Hop()
            if pending_s > _PENDING_EPS_S:
                unwritten.frames = max(
                    0, self._q.frames - self._wr.frames - self._drain.frames)
                unwritten.seconds = pending_s

            def _why(d: dict[str, int]) -> str:
                if not d:
                    return ""
                return " (" + ", ".join(f"{k}={v}" for k, v in sorted(d.items())) + ")"

            first = ("n/a" if self._first_write is None
                     else f"{self._first_write - self._start:.2f}s")
            ok = self._wr.frames and not unwritten.frames and unwritten.seconds == 0.0
            level = logging.INFO if ok else logging.WARNING
            log.log(
                level,
                "pipecat reply #%d done: received=%s queued=%s written=%s "
                "skipped=%s%s drained=%s%s left_in_queue=%s first_write_after=%s span=%.2fs",
                self._count, self._rx, self._q, self._wr, self._skip,
                _why(self._skip_reasons), self._drain, _why(self._drain_reasons),
                unwritten, first, self._last - self._start,
            )
            try:
                from ..core import obs_status
                obs_status.note_reply_done(self._last, self._rx.seconds,
                                           self._wr.seconds, self._skip.seconds)
            except Exception:
                pass


METER = ReplyAudioMeter()

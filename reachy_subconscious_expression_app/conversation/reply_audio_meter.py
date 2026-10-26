"""Per-reply accounting of Pipecat reply audio on its way to the speaker.

One INFO line when a reply starts and one when it ends (no new remote PCM for
``gap_s``), with frame counts and seconds at each hop:

* ``received`` — PCM taken from the Pipecat client (remote TTS),
* ``queued``   — put on the conv output queue for ``play_loop``,
* ``written``  — handed to ``media.push_audio_sample`` (the speaker sink),
* ``skipped``  — dropped before the queue, by reason (asleep, stale turn, ...).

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
    def __init__(self, gap_s: float = DEFAULT_GAP_S) -> None:
        self.gap_s = float(gap_s)
        self._lock = threading.Lock()
        self._count = 0
        self._open = False
        self._reset()

    def _reset(self) -> None:
        self._start = 0.0
        self._last = 0.0
        self._first_write: Optional[float] = None
        self._rx, self._q, self._wr, self._skip = _Hop(), _Hop(), _Hop(), _Hop()
        self._skip_reasons: dict[str, int] = {}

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
            if not self._open or self._t(now) - self._last < self.gap_s:
                return
            self._open = False
            reasons = ""
            if self._skip_reasons:
                reasons = " (" + ", ".join(
                    f"{k}={v}" for k, v in sorted(self._skip_reasons.items())) + ")"
            first = ("n/a" if self._first_write is None
                     else f"{self._first_write - self._start:.2f}s")
            level = logging.INFO if self._wr.frames else logging.WARNING
            log.log(
                level,
                "pipecat reply #%d done: received=%s queued=%s written=%s "
                "skipped=%s%s first_write_after=%s span=%.2fs",
                self._count, self._rx, self._q, self._wr, self._skip, reasons,
                first, self._last - self._start,
            )
            try:
                from ..core import obs_status
                obs_status.note_reply_done(self._last, self._rx.seconds,
                                           self._wr.seconds, self._skip.seconds)
            except Exception:
                pass


METER = ReplyAudioMeter()

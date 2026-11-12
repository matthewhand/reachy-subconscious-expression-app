"""Re-use a boolean gate's answer for a short interval.

Per-frame paths on the conversation loop (mic tee every 20 ms, reply audio
every 20 ms) used to re-read settings, e-stop, sleep-lock and guardian-state
files on every frame. Each stat/open releases the GIL; with other busy
threads in the guardian, getting it back costs about one switch interval
(~5 ms on the robot, measured ~400x the uncontended cost). A handful per
frame starved the WebRTC loop until ICE consent timed out.

A probe that raises is not cached, so the next call retries it. An optional
``epoch`` callable (e.g. ``user_settings.generation``) invalidates the cached
answer as soon as it changes, so in-process setting writes apply at once.
"""
from __future__ import annotations

import threading
import time
from typing import Callable


class ThrottledCheck:
    def __init__(
        self,
        probe: Callable[[], bool],
        *,
        interval_s: float,
        clock: Callable[[], float] = time.monotonic,
        epoch: Callable[[], object] | None = None,
    ) -> None:
        self._epoch = epoch
        self._seen_epoch: object = None
        self._probe = probe
        self._interval_s = float(interval_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._value = False
        self._checked_at: float | None = None

    def __call__(self) -> bool:
        now = self._clock()
        ep = self._epoch() if self._epoch is not None else None
        with self._lock:
            at = self._checked_at
            if at is not None and now - at < self._interval_s and ep == self._seen_epoch:
                return self._value
        value = bool(self._probe())
        with self._lock:
            self._value, self._checked_at, self._seen_epoch = value, now, ep
        return value

    def reset(self) -> None:
        with self._lock:
            self._checked_at = None

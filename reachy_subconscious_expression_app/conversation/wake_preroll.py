"""Keep the user's words from the wake moment until Pipecat is live.

After a wake word the conversation mic and the Pipecat session take
seconds to come up (posture, conv app start-up, WebRTC connect). Speech in
that window used to be lost. The wake-word listener keeps reading the same
mic the whole time, so its ``frame_tap`` buffers those frames here, in
memory only, and the Pipecat client sends them as pre-roll when its track
goes live (``take()``).

Bounded (newest ``WAKE_PREROLL_MAX_S`` kept) and self-expiring
(``WAKE_PREROLL_TTL_S``) so an unused buffer never outlives its chat.
Never written to disk.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Callable

log = logging.getLogger(__name__)

RATE = 16000
WAKE_PREROLL_MAX_S = 15.0
WAKE_PREROLL_TTL_S = 45.0
# A jump in (wall time since the first frame - audio received) larger than
# this is a stretch of mic audio the driver dropped (#201).
GAP_REPORT_S = 0.1
# Total loss above this is logged as a WARNING at hand-over.
LOST_WARN_MS = 300


class WakePreroll:
    """One wake's in-memory mic buffer, fed by the listener thread."""

    def __init__(
        self,
        *,
        listener: Any = None,
        clock: Callable[[], float] = time.monotonic,
        max_s: float = WAKE_PREROLL_MAX_S,
        ttl_s: float = WAKE_PREROLL_TTL_S,
    ) -> None:
        self._listener = listener
        self._clock = clock
        self._max_bytes = int(max_s * RATE) * 2
        self._ttl_s = ttl_s
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._bytes = 0
        self._dropped = 0
        self._active = True
        self.started_at = clock()
        self.first_frame_at: float | None = None
        # #201 loss accounting: the mic runs at real time, so wall time since
        # the first block's start minus audio received is audio that never
        # arrived (driver overflow while the reader thread was stalled).
        self._audio_origin: float | None = None
        self._audio_s = 0.0
        self._deficit_s = 0.0
        self.gaps: list[tuple[float, int]] = []  # (s after wake, ms lost)

    @property
    def active(self) -> bool:
        return self._active

    def push(self, chunk: bytes) -> None:
        if not chunk:
            return
        expired = False
        with self._lock:
            if not self._active:
                return
            now = self._clock()
            if now - self.started_at > self._ttl_s:
                expired = True
                self._active = False
                self._chunks.clear()
                self._bytes = 0
            else:
                if self.first_frame_at is None:
                    self.first_frame_at = now
                    log.info(
                        "wake pre-roll: first mic frame %.0f ms after wake",
                        (now - self.started_at) * 1000,
                    )
                self._account(now, len(chunk) / 2 / RATE)
                self._chunks.append(bytes(chunk))
                self._bytes += len(chunk)
                while self._bytes > self._max_bytes and self._chunks:
                    old = self._chunks.popleft()
                    self._bytes -= len(old)
                    if not self._dropped:
                        log.warning(
                            "wake pre-roll: over %.0f s, dropping oldest audio",
                            self._max_bytes / 2 / RATE,
                        )
                    self._dropped += len(old)
        if expired:
            self._detach()
            log.warning(
                "wake pre-roll: expired unused after %.0f s, discarded",
                self._ttl_s,
            )

    @property
    def lost_ms(self) -> int:
        return int(max(0.0, self._deficit_s) * 1000)

    def _account(self, now: float, dur_s: float) -> None:
        if self._audio_origin is None:
            self._audio_origin = now - dur_s
        self._audio_s += dur_s
        deficit = (now - self._audio_origin) - self._audio_s
        if deficit - self._deficit_s > GAP_REPORT_S:
            self.gaps.append(
                (now - self.started_at, int((deficit - self._deficit_s) * 1000)))
        if deficit > self._deficit_s:
            self._deficit_s = deficit

    def take(self) -> bytes:
        """Stop capturing and return the buffered PCM16 16 kHz mono audio."""
        with self._lock:
            if not self._active:
                return b""
            self._active = False
            data = b"".join(self._chunks)
            self._chunks.clear()
            self._bytes = 0
        self._detach()
        handed_ms = len(data) * 1000 // (2 * RATE)
        after_s = self._clock() - self.started_at
        lost = self.lost_ms
        if lost > LOST_WARN_MS:
            worst = sorted(self.gaps, key=lambda g: -g[1])[:5]
            log.warning(
                "wake pre-roll: handed %d ms to the conversation %.2f s after "
                "wake; %d ms of mic audio lost (wake mic reads stalled past the "
                "driver buffer); biggest gaps: %s",
                handed_ms, after_s, lost,
                ", ".join(f"+{t:.2f}s {ms}ms" for t, ms in worst) or "none",
            )
        else:
            log.info(
                "wake pre-roll: handed %d ms to the conversation %.2f s after "
                "wake (%d ms lost)", handed_ms, after_s, lost,
            )
        return data

    def cancel(self, reason: str = "") -> None:
        with self._lock:
            was = self._active
            self._active = False
            self._chunks.clear()
            self._bytes = 0
        self._detach()
        if was:
            log.info("wake pre-roll: discarded (%s)", reason or "cancelled")

    def _detach(self) -> None:
        lst = self._listener
        if lst is None:
            return
        try:
            if getattr(lst, "frame_tap", None) == self.push:
                lst.frame_tap = None
        except Exception:
            log.warning("wake pre-roll: could not detach mic tap", exc_info=True)


_lock = threading.Lock()
_current: WakePreroll | None = None


def begin(
    listener: Any, *, reason: str = "",
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Start buffering the listener's mic frames for the coming chat."""
    global _current
    if listener is None or not hasattr(listener, "frame_tap"):
        log.warning("wake pre-roll: no wake-word mic to tap (reason=%s); "
                    "speech before the conversation is live will be lost",
                    reason)
        return False
    # One critical section: cancel, busy check and tap install must not
    # interleave with another begin() (Amazon Q review on #200).
    with _lock:
        prev, _current = _current, None
        if prev is not None:
            prev.cancel("superseded by a new wake")
        if getattr(listener, "frame_tap", None) is not None:
            log.warning("wake pre-roll: mic tap busy (reason=%s); speech "
                        "before the conversation is live will be lost", reason)
            return False
        wp = WakePreroll(listener=listener, clock=clock)
        listener.frame_tap = wp.push
        _current = wp
    log.info("wake pre-roll: capturing from wake (reason=%s, in memory only, "
             "max %.0f s)", reason, WAKE_PREROLL_MAX_S)
    return True


def take() -> bytes:
    """Hand the buffered audio to the conversation (once) and stop the tap."""
    global _current
    with _lock:
        wp, _current = _current, None
    return wp.take() if wp is not None else b""


def cancel(reason: str = "") -> None:
    global _current
    with _lock:
        wp, _current = _current, None
    if wp is not None:
        wp.cancel(reason)


def reset_for_tests() -> None:
    cancel("test reset")

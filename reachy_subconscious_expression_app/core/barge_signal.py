"""Issue #61 — in-process barge-in signal shared by the conversation pipeline
and the expression model.

The folded guardian hosts the local conversation pipeline and the subconscious
(with its ExpressionLLM thread) in ONE process, so a tiny thread-safe module
state is enough:

* ``note_turn_cancelled()`` — the pipeline cancelled a turn (barge-in or a
  merged utterance). Bumps :func:`cancel_generation`; an expression call that
  started under an older generation discards its result.
* ``note_barge_event(kind)`` — any utterance that arrived while Reachy was
  busy (accepted interrupt or rejected candidate). :func:`storm_active` is true
  when at least ``REACHY_EXPRESS_STORM_COUNT`` (default 3) such events landed
  within ``REACHY_EXPRESS_STORM_WINDOW_S`` (default 20 s) — e.g. a TV talking
  over the chat — and the expression model skips its calls meanwhile.

Never raises; all state is best-effort observability for throttling.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque

_lock = threading.Lock()
_events: deque[tuple[float, str]] = deque(maxlen=256)
_cancel_gen = 0


def _env_float(name: str, default: float) -> float:
    try:
        raw = (os.environ.get(name) or "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


def storm_window_s() -> float:
    return max(0.0, _env_float("REACHY_EXPRESS_STORM_WINDOW_S", 20.0))


def storm_count() -> int:
    return max(1, int(_env_float("REACHY_EXPRESS_STORM_COUNT", 3)))


def note_barge_event(kind: str, now: float | None = None) -> None:
    t = time.monotonic() if now is None else now
    with _lock:
        _events.append((t, str(kind)))


def note_turn_cancelled() -> int:
    """Bump + return the cancel generation."""
    global _cancel_gen
    with _lock:
        _cancel_gen += 1
        return _cancel_gen


def cancel_generation() -> int:
    with _lock:
        return _cancel_gen


def recent_events(window_s: float | None = None, now: float | None = None) -> int:
    t = time.monotonic() if now is None else now
    w = storm_window_s() if window_s is None else window_s
    with _lock:
        return sum(1 for ts, _k in _events if t - ts <= w)


def storm_active(now: float | None = None) -> bool:
    return recent_events(now=now) >= storm_count()


def reset_for_tests() -> None:
    global _cancel_gen
    with _lock:
        _events.clear()
        _cancel_gen = 0

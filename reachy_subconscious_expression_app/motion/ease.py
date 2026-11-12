"""Easing curves for the first-frame goto (issue #77).

The SDK's ``play_move(..., initial_goto_duration=0)`` jumps to frame 0.
A cosine (or min-jerk) ramp of at least ``MIN_INITIAL_GOTO_S`` keeps the
per-tick step under ``MAX_STEP_DEG`` at the default 100 Hz stream.
"""

from __future__ import annotations

import math

MIN_INITIAL_GOTO_S = 0.3
MAX_STEP_DEG = 5.0
PLAY_HZ = 100.0


def cosine_ease(u: float) -> float:
    """Cosine ease-in-out on ``u`` in [0, 1]. 0 at start, 1 at end."""
    if u <= 0.0:
        return 0.0
    if u >= 1.0:
        return 1.0
    return 0.5 - 0.5 * math.cos(math.pi * float(u))


def minjerk_ease(u: float) -> float:
    """Quintic min-jerk polynomial on ``u`` in [0, 1]."""
    if u <= 0.0:
        return 0.0
    if u >= 1.0:
        return 1.0
    u = float(u)
    return u * u * u * (u * (6.0 * u - 15.0) + 10.0)


def ease_duration_s(
    max_delta_deg: float,
    *,
    min_s: float = MIN_INITIAL_GOTO_S,
    max_step_deg: float = MAX_STEP_DEG,
    hz: float = PLAY_HZ,
) -> float:
    """Seconds needed so no tick exceeds ``max_step_deg`` at ``hz``."""
    dt = 1.0 / float(hz or PLAY_HZ)
    need = abs(float(max_delta_deg)) / max(float(max_step_deg), 1e-6) * dt
    return max(float(min_s), need)


def clamp_goto_duration(duration: float | None) -> float:
    """Never return 0 — the SDK default that produces a step start."""
    try:
        v = MIN_INITIAL_GOTO_S if duration is None else float(duration)
    except (TypeError, ValueError):
        v = MIN_INITIAL_GOTO_S
    if v <= 0.0 or not math.isfinite(v):
        v = MIN_INITIAL_GOTO_S
    return max(v, MIN_INITIAL_GOTO_S)

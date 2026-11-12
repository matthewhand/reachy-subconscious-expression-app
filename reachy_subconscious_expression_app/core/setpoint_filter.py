"""Setpoint hygiene for app-side motor writers (motor-whine fix).

Pure helpers, no motors, no SDK import. Live evidence (2026-10-06 chat):
the app's tracking / ambient layers kept re-targeting the head + body
servos with small corrections, and every extra goto keeps the PID loops
working around a held point (audible whine on the body motor and the
Stewart servos). These helpers keep each writer quiet unless a change is
worth making:

* **deadband** - skip a target whose change from the last SENT target is
  below a small threshold (default 0.5 deg),
* **EMA** - low-pass a noisy measured target (pose-keypoint jitter) before
  it becomes a setpoint,
* **rate cap** - a minimum interval between non-forced commands from a
  goto-based writer (default 0.5 s, i.e. <= 2 Hz; each goto interpolates
  for ~0.6 s, so re-targeting faster only interrupts its own move),
* **clamp** - keep targets a margin away from the SDK joint limits so a
  servo is never asked to hold a pose pressed against a hard stop.

Env (read at call time, garbage falls back to the default):

``REACHY_MOTOR_DEADBAND_DEG``     0.5   min change worth sending
``REACHY_TRACK_EMA_ALPHA``        0.5   EMA weight of the newest sample (1 = off)
``REACHY_TRACK_MIN_INTERVAL_S``   0.5   min seconds between tracking commands
``REACHY_JOINT_LIMIT_MARGIN_DEG`` 5.0   distance kept from SDK joint limits
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Optional, Sequence

from ..subconscious import sdk_limits

DEADBAND_ENV = "REACHY_MOTOR_DEADBAND_DEG"
EMA_ALPHA_ENV = "REACHY_TRACK_EMA_ALPHA"
MIN_INTERVAL_ENV = "REACHY_TRACK_MIN_INTERVAL_S"
LIMIT_MARGIN_ENV = "REACHY_JOINT_LIMIT_MARGIN_DEG"

DEFAULT_DEADBAND_DEG = 0.5
DEFAULT_EMA_ALPHA = 0.5
DEFAULT_MIN_INTERVAL_S = 0.5
DEFAULT_LIMIT_MARGIN_DEG = 5.0


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return lo if v < lo else hi if v > hi else v


def deadband_deg() -> float:
    return _env_float(DEADBAND_ENV, DEFAULT_DEADBAND_DEG, 0.0, 10.0)


def ema_alpha() -> float:
    # alpha must stay > 0 or the filter would never follow the target.
    return _env_float(EMA_ALPHA_ENV, DEFAULT_EMA_ALPHA, 0.05, 1.0)


def min_interval_s() -> float:
    return _env_float(MIN_INTERVAL_ENV, DEFAULT_MIN_INTERVAL_S, 0.0, 10.0)


def limit_margin_deg() -> float:
    return _env_float(LIMIT_MARGIN_ENV, DEFAULT_LIMIT_MARGIN_DEG, 0.0, 20.0)


# ---- deadband -----------------------------------------------------------

def max_delta(new: Sequence[float], last: Optional[Sequence[float]]) -> float:
    """Largest per-axis |new - last|; inf when there is no comparable last."""
    if last is None or len(new) != len(last) or not new:
        return math.inf
    return max(abs(float(a) - float(b)) for a, b in zip(new, last))


def exceeds_deadband(new: Sequence[float], last: Optional[Sequence[float]],
                     deadband: Optional[float] = None) -> bool:
    """True iff ``new`` differs from the last SENT target by >= deadband on
    any axis (or nothing was sent yet). Same units on both sides."""
    db = deadband_deg() if deadband is None else float(deadband)
    return max_delta(new, last) >= db


# ---- EMA ----------------------------------------------------------------

class Ema:
    """Exponential moving average of a scalar; the first sample seeds it."""

    def __init__(self, alpha: Optional[float] = None) -> None:
        self._alpha = alpha
        self.value: Optional[float] = None

    @property
    def alpha(self) -> float:
        return ema_alpha() if self._alpha is None else self._alpha

    def reset(self) -> None:
        self.value = None

    def update(self, sample: float) -> float:
        if self.value is None:
            self.value = float(sample)
        else:
            a = self.alpha
            self.value = a * float(sample) + (1.0 - a) * self.value
        return self.value


# ---- rate cap -----------------------------------------------------------

class RateLimiter:
    """Minimum interval between commands; ``force`` bypasses (and re-arms)."""

    def __init__(self, min_interval: Optional[float] = None) -> None:
        self._min = min_interval
        self.last_ts: Optional[float] = None

    @property
    def min_interval(self) -> float:
        return min_interval_s() if self._min is None else self._min

    def ready(self, now: float) -> bool:
        return self.last_ts is None or (now - self.last_ts) >= self.min_interval

    def mark(self, now: float) -> None:
        self.last_ts = now

    def reset(self) -> None:
        self.last_ts = None


# ---- clamp --------------------------------------------------------------

@dataclass(frozen=True)
class SafePose:
    body_yaw: float      # degrees
    head_yaw: float      # degrees, WORLD frame (body + relative)
    head_pitch: float    # degrees
    clamped: bool


def _clip(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def clamp_away_from_limits(body_yaw: float, head_yaw_world: float,
                           head_pitch: float,
                           margin: Optional[float] = None) -> SafePose:
    """Keep a world-frame tracking target ``margin`` deg inside the SDK
    limits: body yaw, head pitch, and the head-vs-body yaw delta (the cable
    strain limit, ``sdk_limits.BODY_HEAD_YAW_DELTA_MAX``)."""
    m = limit_margin_deg() if margin is None else max(0.0, float(margin))
    by = _clip(body_yaw, sdk_limits.BODY_YAW_MIN + m, sdk_limits.BODY_YAW_MAX - m)
    dmax = max(0.0, sdk_limits.BODY_HEAD_YAW_DELTA_MAX - m)
    hy = _clip(head_yaw_world, by - dmax, by + dmax)
    hp = _clip(head_pitch, sdk_limits.HEAD_PITCH_MIN + m,
               sdk_limits.HEAD_PITCH_MAX - m)
    changed = (by, hy, hp) != (body_yaw, head_yaw_world, head_pitch)
    return SafePose(by, hy, hp, changed)

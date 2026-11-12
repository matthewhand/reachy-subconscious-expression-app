"""Engagement + tracker-lock gate for subconscious animations.

A noise-woken Statue, idle, sleep, or the wave-sampling pass must not play
ambient motion. When a live chat has a recent user turn (or Reachy is
speaking) *and* the face/person lock has been held steadily, the guardian
pauses tracking motor output for exactly the animation, keeps the vision
pipeline running, then restores with the existing deadband / EMA so the
head does not snap back.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("anim_handoff")

ENGAGED_TURN_ENV = "REACHY_ANIM_ENGAGED_TURN_S"
LOCK_HOLD_ENV = "REACHY_ANIM_LOCK_HOLD_S"
LOCK_ERR_ENV = "REACHY_ANIM_LOCK_ERR_DEG"
COOLDOWN_ENV = "REACHY_ANIM_COOLDOWN_S"

DEFAULT_ENGAGED_TURN_S = 30.0
DEFAULT_LOCK_HOLD_S = 1.5
DEFAULT_LOCK_ERR_DEG = 8.0
DEFAULT_COOLDOWN_S = 8.0

def user_turn_file() -> Path:
    """Persistent stamp of the last real user turn (env override, else state dir)."""
    from ..core.state_paths import persistent_path
    return persistent_path("REACHY_USER_TURN_FILE", "user-turn.ts")


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return lo if v < lo else hi if v > hi else v


def engaged_turn_s() -> float:
    return _env_float(ENGAGED_TURN_ENV, DEFAULT_ENGAGED_TURN_S, 5.0, 300.0)


def lock_hold_s() -> float:
    return _env_float(LOCK_HOLD_ENV, DEFAULT_LOCK_HOLD_S, 0.3, 10.0)


def lock_err_deg() -> float:
    return _env_float(LOCK_ERR_ENV, DEFAULT_LOCK_ERR_DEG, 1.0, 30.0)


def cooldown_s() -> float:
    return _env_float(COOLDOWN_ENV, DEFAULT_COOLDOWN_S, 1.0, 120.0)


def mark_user_turn() -> None:
    """Stamp a real (non-noise) user chat turn. Best-effort, never raises."""
    try:
        path = user_turn_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{time.time():.3f}\n")
    except Exception:
        log.debug("mark_user_turn failed", exc_info=True)


def user_turn_age_s() -> float:
    """Seconds since the last real user turn; +inf if never stamped."""
    try:
        return max(0.0, time.time() - user_turn_file().stat().st_mtime)
    except FileNotFoundError:
        return float("inf")
    except Exception:
        log.debug("user_turn_age_s failed", exc_info=True)
        return float("inf")


@dataclass(frozen=True)
class GateSnapshot:
    engaged: bool
    speaking: bool
    user_turn_age_s: float
    lock_held_s: float
    lock_error_deg: float
    locked: bool
    statue: bool
    sleeping: bool
    wave_sampling: bool
    allow: bool


def evaluate_gate(
    *,
    chat_active: bool,
    user_turn_age_s: float,
    speaking: bool,
    statue: bool,
    sleeping: bool,
    idle: bool,
    wave_sampling: bool,
    lock_held_s: float,
    lock_error_deg: float,
    engaged_turn_s: float | None = None,
    lock_hold_s: float | None = None,
    lock_err_deg: float | None = None,
) -> GateSnapshot:
    turn_lim = DEFAULT_ENGAGED_TURN_S if engaged_turn_s is None else engaged_turn_s
    hold_lim = DEFAULT_LOCK_HOLD_S if lock_hold_s is None else lock_hold_s
    err_lim = DEFAULT_LOCK_ERR_DEG if lock_err_deg is None else lock_err_deg
    engaged = (
        bool(chat_active)
        and not statue
        and not sleeping
        and not idle
        and not wave_sampling
        and (bool(speaking) or float(user_turn_age_s) <= turn_lim)
    )
    locked = float(lock_held_s) >= hold_lim and float(lock_error_deg) <= err_lim
    return GateSnapshot(
        engaged=engaged,
        speaking=bool(speaking),
        user_turn_age_s=float(user_turn_age_s),
        lock_held_s=float(lock_held_s),
        lock_error_deg=float(lock_error_deg),
        locked=locked,
        statue=bool(statue),
        sleeping=bool(sleeping),
        wave_sampling=bool(wave_sampling),
        allow=engaged and locked,
    )


class AnimHandoff:
    """One-at-a-time pause / restore / abort / cooldown for tracking motors."""

    def __init__(
        self,
        cooldown_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cooldown_s = DEFAULT_COOLDOWN_S if cooldown_s is None else float(cooldown_s)
        self._clock = clock or time.monotonic
        self._until: float | None = None
        self._playing = False
        self._restore_off = False
        self._cooldown_until = 0.0
        self.aborted_reason: str | None = None
        self.last_gate: GateSnapshot | None = None

    @property
    def playing(self) -> bool:
        return self._playing

    def motors_paused(self, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        if self._restore_off:
            return True
        if self._until is None:
            return False
        return now < self._until

    def can_start(self, gate: GateSnapshot, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        if not gate.allow:
            return False
        if self._playing:
            return False
        if now < self._cooldown_until:
            return False
        return True

    def start(self, duration_s: float, gate: GateSnapshot,
              now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        if not self.can_start(gate, now):
            return False
        dur = max(0.05, float(duration_s))
        self._playing = True
        self._restore_off = False
        self.aborted_reason = None
        self._until = now + dur
        self.last_gate = gate
        log.info(
            "anim-handoff: start duration=%.2fs engaged=%s lock_held=%.2fs "
            "lock_err=%.1fdeg pause_until=%.3f",
            dur, gate.engaged, gate.lock_held_s, gate.lock_error_deg, self._until,
        )
        return True

    def finish(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        if self._restore_off:
            return
        was = self._playing
        self._playing = False
        self._until = None
        self._restore_off = False
        self._cooldown_until = now + self._cooldown_s
        if was:
            log.info(
                "anim-handoff: restore now=%.3f cooldown=%.1fs",
                now, self._cooldown_s,
            )

    def abort(self, reason: str, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        was_playing = self._playing or (
            self._until is not None and now < self._until)
        self._playing = False
        self._until = None
        self.aborted_reason = str(reason)
        if not was_playing:
            return
        self._restore_off = True
        self._cooldown_until = now + self._cooldown_s
        log.info("anim-handoff: abort reason=%s now=%.3f (tracking stays off)",
                 reason, now)

    def clear(self) -> None:
        """Wake / chat start / Statue exit: tracking may run again."""
        self._playing = False
        self._until = None
        self._restore_off = False
        self.aborted_reason = None

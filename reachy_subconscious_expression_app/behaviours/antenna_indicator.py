"""Listening-state antenna indicator (issue #259).

In **Sleep** and **Statue** (including the motors-off Statue rest) the
antennas show what Reachy is listening for:

=================  ==================  ===================
listening          Reachy's LEFT       Reachy's RIGHT
=================  ==================  ===================
nothing            100% down           100% down
wake word only     up                  100% down
noise wake only    100% down           up
both               up                  up
=================  ==================  ===================

Left/right are Reachy's own (SDK motor names ``left_antenna`` /
``right_antenna``). Facing the robot, its left antenna is on your right.

*Wake word listening* is the guardian's ``wake_word_armed``. *Noise
listening* is noise-to-Statue (issue #63) being able to fire: unlocked Sleep,
``noise_wake_enabled`` on, not guard, not e-stopped, listener running.

Every other mode (Active, Chat, Guard, Puppet) keeps the antennas up. Their
awake motion owns the antennas: wake lands at the SDK home pose
(:data:`AWAKE_POSE`), so the indicator never parks them down there.

Angles are the Reachy Mini SDK constants, in SDK order ``[right, left]``
radians: up = ``INIT_ANTENNAS_JOINT_POSITIONS`` (about 10 degrees off
vertical), 100% down = ``SLEEP_ANTENNAS_JOINT_POSITIONS`` (the sleep fold).

Hardware (verified on Reachy, SDK 1.8.4): while the daemon's motor mode is
``disabled`` it does **not** write antenna targets to the servos, so a
target-only write does nothing in Sleep. :func:`apply_pose` therefore does a
short torque-on, ease, torque-off. ``enable_motors()`` pins every joint at
its present pose first, so the head does not move. Unpowered, the XL330
antennas hold both the up pose and the fold.

This module is pure apart from :func:`apply_pose`, which only talks to the
handle it is given. The guardian decides when to call it.
"""
from __future__ import annotations

import logging
import math
import time
from typing import Callable, Optional, Sequence

log = logging.getLogger("antenna-indicator")

# SDK order is [right, left]. "Down" is negative for the right antenna and
# positive for the left one (SLEEP_ANTENNAS_JOINT_POSITIONS = [-3.05, 3.05]).
RIGHT_UP = -0.1745
LEFT_UP = 0.1745
RIGHT_DOWN = -3.05
LEFT_DOWN = 3.05

AWAKE_POSE = [RIGHT_UP, LEFT_UP]

INDICATOR_MODES = frozenset({"sleep", "statue", "statue_rest"})
ANTENNA_IDS = ["left_antenna", "right_antenna"]

# Classification bands on the "fold" angle (0 = vertical, + = toward down).
# Up: within ~34 degrees of vertical. Down: past ~57 degrees. On the live
# robot the commanded 175 degree fold stalls on the body: ~115-127 degrees
# with the head in its sleep pose, ~103-149 degrees with the head rolled by
# the Statue peek, and as little as ~83 degrees for the right antenna with the
# peek's 32 degree yaw. Those all read as down (no retry loop).
UP_MAX_RAD = 0.6
DOWN_MIN_RAD = 1.0

MOVE_S = 1.5
SETTLE_S = 0.3
DEFAULT_BACKOFF_S = (15.0, 30.0, 60.0, 120.0, 300.0)

_sleep = time.sleep


def target_for(mode: Optional[str], *, wake_listening: bool,
               noise_listening: bool) -> Optional[list[float]]:
    """SDK ``[right, left]`` target for an indicator mode, else None.

    None means "not the indicator's business": the awake modes keep the
    antennas up through their own motion.
    """
    if mode not in INDICATOR_MODES:
        return None
    right = RIGHT_UP if noise_listening else RIGHT_DOWN
    left = LEFT_UP if wake_listening else LEFT_DOWN
    return [right, left]


def _fold(pose: Sequence[float]) -> tuple[float, float]:
    """(right, left) fold angles: 0 = vertical, positive = toward down."""
    return -float(pose[0]), float(pose[1])


def _band(fold: float) -> str:
    if abs(fold) <= UP_MAX_RAD:
        return "up"
    if fold >= DOWN_MIN_RAD:
        return "down"
    return "between"


def classify(pose) -> Optional[tuple[str, str]]:
    """(right, left) as ``up`` / ``down`` / ``between``; None if unreadable."""
    try:
        if pose is None or len(pose) < 2:
            return None
        right, left = _fold(pose)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(right) and math.isfinite(left)):
        return None
    return _band(right), _band(left)


def matches(present, target: Sequence[float]) -> bool:
    got = classify(present)
    return got is not None and got == classify(target)


def describe(target) -> Optional[dict]:
    """``{"left": "up"|"down", "right": ...}`` for UI / logs / state."""
    got = classify(target)
    if got is None:
        return None
    return {"left": got[1], "right": got[0]}


class IndicatorController:
    """Decide when the indicator needs a motor move.

    Moves only when the live pose does not already show the wanted state.
    A target change moves at once. A move that did not land retries with
    backoff, so an obstructed antenna is never hammered.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 backoff_s: Sequence[float] = DEFAULT_BACKOFF_S) -> None:
        self._clock = clock
        self._backoff = tuple(backoff_s) or DEFAULT_BACKOFF_S
        self.target: Optional[list[float]] = None
        self._applied = False
        self._failures = 0
        self._next_try = 0.0

    def reset(self) -> None:
        self.target = None
        self._applied = False
        self._failures = 0
        self._next_try = 0.0

    def decide(self, mode: Optional[str], *, wake: bool, noise: bool,
               present) -> Optional[list[float]]:
        tgt = target_for(mode, wake_listening=wake, noise_listening=noise)
        if tgt is None:
            self.reset()
            return None
        if tgt != self.target:
            self.target = tgt
            self._applied = False
            self._failures = 0
            self._next_try = 0.0
        if present is not None:
            if matches(present, tgt):
                self._failures = 0
                self._next_try = 0.0
                return None
        elif self._applied:
            return None                    # unreadable: one move per target
        if self._clock() < self._next_try:
            return None
        return list(tgt)

    def note_result(self, target, *, ok: bool, present) -> None:
        if target is None:
            return
        self._applied = bool(ok)
        if present is None and ok:
            self._failures = 0
            self._next_try = 0.0
            return
        if ok and matches(present, target):
            self._failures = 0
            self._next_try = 0.0
            return
        self._failures += 1
        delay = self._backoff[min(self._failures, len(self._backoff)) - 1]
        self._next_try = self._clock() + delay

    def note_skipped(self) -> None:
        """The move could not run (busy lock): try again next tick."""


def apply_pose(reachy, target: Sequence[float], *, motors_disabled: bool,
               duration: float = MOVE_S, settle: float = SETTLE_S,
               sleep: Optional[Callable[[float], None]] = None) -> bool:
    """Move the antennas to ``target`` and leave them unpowered.

    ``motors_disabled`` (Sleep / Statue rest): full ``enable_motors()``,
    because the daemon ignores antenna targets while disabled; then
    ``disable_motors()`` so the robot ends de-energised. Otherwise only the
    antenna torque is toggled and the head stays powered.
    Never raises. True if the move command completed.
    """
    if reachy is None:
        return False
    pause = sleep or _sleep
    goto = getattr(reachy, "_antenna_ungated_goto_target", None)
    if not callable(goto):
        goto = getattr(reachy, "goto_target", None)
    if not callable(goto):
        return False
    try:
        if target is None or len(target) < 2:
            return False
        angles = [float(target[0]), float(target[1])]
        dur = float(duration)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(angles[0]) and math.isfinite(angles[1]) and math.isfinite(dur) and dur >= 0):
        return False
    ok = False
    try:
        if motors_disabled:
            reachy.enable_motors()
        else:
            reachy.enable_motors(ids=list(ANTENNA_IDS))
        goto(antennas=angles, body_yaw=None, duration=dur)
        if settle:
            pause(settle)
        ok = True
    except Exception:
        log.warning("antenna indicator move failed", exc_info=True)
    finally:
        if motors_disabled:
            try:
                reachy.disable_motors()
            except Exception:
                log.warning("antenna indicator: disable_motors failed",
                            exc_info=True)
        try:
            reachy.disable_motors(ids=list(ANTENNA_IDS))
        except Exception:
            log.debug("antenna indicator: antenna torque off failed",
                      exc_info=True)
    return ok

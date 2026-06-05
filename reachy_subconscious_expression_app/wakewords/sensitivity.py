"""Sleep→wake wake-word sensitivity schedule (M89).

When the robot is *told* to sleep (a ``go_to_sleep`` tool call, the WebUI
sleep control, the guardian's idle-sleep timer) we don't want it to bounce
straight back awake on the first stray "okay nabu" the room throws at it —
nor do we want it deaf forever, *nor* do we want to punish someone who walks
up and deliberately wakes it a few minutes later. The curve that starts when
sleep engages is a three-phase shape:

  1. HARD LOCKOUT (>= ``LOCKOUT_S``, default 10 s): no wake can fire *at all*.
     This is the safety floor — a person saying "goodbye" as the robot sleeps
     can't re-trigger it on the tail of their own sentence.
  2. LEAST SENSITIVE (the next ~``LOWSENS_S``, default 10 min): the detector is
     held at its hardest threshold. The robot just went to sleep and should
     resist random TV / ambient chatter — but a *deliberate* wakeword must
     still get through (see the tuning note below).
  3. SLOW RAMP (over the following ~``RAMP_S``, default 24 h): sensitivity
     climbs LINEARLY back to normal, so a robot left alone overnight is fully
     responsive again by morning.

TUNING — softened defaults (2026-06-05). The original shape (a 1 h plateau at
``MAX_THRESH_DELTA`` = 0.30) was found, in live use, to make INTENTIONAL waking
impossible for far too long: ~15 min after an auto-sleep the threshold was
still bumped by nearly +0.30, so a person standing in front of the robot saying
the wakeword on purpose could not wake it. That over-corrects for the real
target (random ambient noise). The defaults are now ``MAX_THRESH_DELTA`` = 0.12
and ``LOWSENS_S`` = 600 s (10 min): the bump is *modest* — enough to shrug off
stray TV/room noise that only grazes the base cutoff, but a clearly-spoken
wakeword (whose score sits comfortably above ``base + 0.12``) still wakes the
robot throughout the window — and the least-sensitive plateau is short, so even
a near-threshold deliberate wake is easy again within minutes. The 10 s hard
lockout is unchanged (it is the safety floor, not an anti-random measure).
Every knob remains env-overridable, so a deployment that wants the old
aggressive shape can simply raise ``REACHY_WAKE_MAX_THRESH_DELTA`` /
``REACHY_WAKE_LOWSENS_S`` back up.

After the ramp completes — or any time the curve is not engaged — sensitivity
is exactly 1.0 (normal) and the effective threshold equals the caller's base,
i.e. the default detection path is BYTE-FOR-BYTE unchanged. Nothing here runs
unless something first calls :meth:`engage`.

This module is deliberately pure: no I/O, no threads, no robot connection. A
clock is injected via the ``now`` argument on every query method so tests can
drive synthetic time, exactly like :class:`auto_quiet.AutoQuietController`. The
env-overridable constants are read *at call time* (not at import) so a test can
``monkeypatch.setenv(...)`` before exercising the schedule.

  ``0`` = least sensitive (hardest to wake), ``1`` = normal sensitivity.
  Higher *threshold* = less sensitive; the curve raises the threshold while it
  is engaged and relaxes it back to ``base`` as sensitivity returns to 1.0.

The integrator wires this in front of the wake decision: while the schedule is
engaged the listener compares each detector's score against
``effective_threshold(base, now)`` instead of ``base``, and suppresses the
wake entirely while :meth:`is_locked` is True. :meth:`clear` is called the
moment the robot genuinely wakes, so an active session is never suppressed and
the *next* sleep restarts the curve from the top.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

log = logging.getLogger("wakeword-sensitivity")


# ---- env-tunable knobs --------------------------------------------------
#
# Read lazily at call time via the helper below so tests can override them
# with ``monkeypatch.setenv`` before any query. Defaults softened 2026-06-05
# (see the module docstring's TUNING note): the plateau and threshold bump
# were lowered so a DELIBERATE wakeword still wakes the robot within the
# window while random ambient noise is still resisted.

# Hard lockout: NO wake may fire for at least this long after sleep engages.
# UNCHANGED — this is the safety floor, not an anti-random-wake measure.
DEFAULT_LOCKOUT_S = 10.0
# Least-sensitive plateau immediately AFTER the lockout (~10 min). Short so a
# person who walks up and intentionally wakes the robot a few minutes after it
# auto-slept isn't stonewalled (was 3600 s / 1 h — too punishing for real use).
DEFAULT_LOWSENS_S = 600.0
# Linear ramp back to normal sensitivity AFTER the plateau (~24 h).
DEFAULT_RAMP_S = 86_400.0
# Most we ever add to the base detection threshold (at sensitivity 0). A MODEST
# bump: it shrugs off TV/room noise that only grazes the base cutoff, but a
# clearly-spoken wakeword sits well above ``base + 0.12`` and still fires (was
# 0.30, which suppressed even deliberate wakewords for the whole plateau).
DEFAULT_MAX_THRESH_DELTA = 0.12

# Names exposed for the integrator (also the strings tests monkeypatch).
ENV_LOCKOUT_S = "REACHY_WAKE_LOCKOUT_S"
ENV_LOWSENS_S = "REACHY_WAKE_LOWSENS_S"
ENV_RAMP_S = "REACHY_WAKE_RAMP_S"
ENV_MAX_THRESH_DELTA = "REACHY_WAKE_MAX_THRESH_DELTA"

# Effective threshold is clamped strictly below this so a detector that
# compares ``score > threshold`` can still — in principle — fire on a
# perfect 1.0 score even at the hardest setting. (Belt-and-braces: the
# lockout already blocks the early window; this just keeps the late
# plateau from becoming an accidental permanent deafness if MAX_THRESH_DELTA
# is mis-tuned above 1.0.)
_THRESHOLD_CEILING = 0.999


def _env_float(name: str, default: float) -> float:
    """Parse a float env var, falling back to ``default`` on missing/garbled
    values. Matches :func:`auto_quiet._env_float` so the two subsystems read
    their knobs identically."""
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


class WakeSensitivitySchedule:
    """Stateful, clock-injected sleep→wake sensitivity curve.

    Holds only two pieces of state — whether the curve is currently engaged
    and, if so, the monotonic-ish ``sleep_start`` timestamp it was engaged at.
    Every query takes ``now`` (seconds, same clock as was passed to
    :meth:`engage`) so the schedule is fully deterministic under test. The
    env-overridable constants are read on each call, never cached, so a live
    re-tune (or a test's ``monkeypatch.setenv``) takes effect immediately.

    Not engaged is the identity state: :meth:`is_locked` False,
    :meth:`sensitivity` 1.0, :meth:`effective_threshold` returns ``base``
    unchanged — the default wake path is untouched.
    """

    def __init__(self) -> None:
        self._engaged: bool = False
        self._sleep_start: Optional[float] = None

    # ---- knob accessors (read env at call time) ----------------------

    @property
    def lockout_s(self) -> float:
        """Hard-lockout duration (s). ``REACHY_WAKE_LOCKOUT_S``."""
        return _env_float(ENV_LOCKOUT_S, DEFAULT_LOCKOUT_S)

    @property
    def lowsens_s(self) -> float:
        """Least-sensitive plateau duration (s). ``REACHY_WAKE_LOWSENS_S``."""
        return _env_float(ENV_LOWSENS_S, DEFAULT_LOWSENS_S)

    @property
    def ramp_s(self) -> float:
        """Linear ramp-to-normal duration (s). ``REACHY_WAKE_RAMP_S``."""
        return _env_float(ENV_RAMP_S, DEFAULT_RAMP_S)

    @property
    def max_thresh_delta(self) -> float:
        """Max threshold bump at sensitivity 0. ``REACHY_WAKE_MAX_THRESH_DELTA``."""
        return _env_float(ENV_MAX_THRESH_DELTA, DEFAULT_MAX_THRESH_DELTA)

    # ---- engage / clear ----------------------------------------------

    @property
    def engaged(self) -> bool:
        """True iff the curve is currently active (a sleep engaged it and no
        :meth:`clear` has happened since)."""
        return self._engaged

    @property
    def sleep_start(self) -> Optional[float]:
        """The ``now`` value the curve was last engaged at, or None."""
        return self._sleep_start

    def engage(self, now: Optional[float] = None) -> None:
        """Start (or restart) the curve, recording ``sleep_start = now``.

        Called when the robot is told to sleep. Restarting an already-engaged
        schedule simply re-stamps ``sleep_start`` so a second sleep request
        re-arms the full lockout + plateau from scratch (matches the
        listener's detector-reset on re-arm).
        """
        t = now if now is not None else time.monotonic()
        self._sleep_start = t
        self._engaged = True
        log.info(
            "wake-sensitivity engaged at t=%.3f (lockout=%.0fs, lowsens=%.0fs, "
            "ramp=%.0fs, max_delta=%.3f)",
            t, self.lockout_s, self.lowsens_s, self.ramp_s, self.max_thresh_delta,
        )

    def clear(self) -> None:
        """Disengage the curve — back to normal sensitivity immediately.

        Called when the robot *genuinely* wakes (a wake fired and was accepted)
        so an active conversation is never suppressed by a still-decaying
        curve, and so the next sleep restarts the schedule fresh rather than
        resuming a partially-ramped one. Idempotent.
        """
        if self._engaged:
            log.info("wake-sensitivity cleared (back to normal sensitivity)")
        self._engaged = False
        self._sleep_start = None

    # ---- queries -----------------------------------------------------

    def _elapsed(self, now: float) -> Optional[float]:
        """Seconds since ``sleep_start`` (>= 0), or None if not engaged.

        Clamped at 0 so a ``now`` that drifts slightly behind ``sleep_start``
        (clock jitter) reads as "just slept" rather than a negative elapsed.
        """
        if not self._engaged or self._sleep_start is None:
            return None
        return max(0.0, now - self._sleep_start)

    def is_locked(self, now: Optional[float] = None) -> bool:
        """True iff engaged AND still inside the hard lockout window.

        While this is True the integrator MUST NOT let any wake fire,
        regardless of score — this is the absolute safety floor.
        """
        t = now if now is not None else time.monotonic()
        elapsed = self._elapsed(t)
        if elapsed is None:
            return False
        return elapsed < self.lockout_s

    def sensitivity(self, now: Optional[float] = None) -> float:
        """Current sensitivity in ``[0.0, 1.0]`` (0 = least, 1 = normal).

        * Not engaged → ``1.0`` (normal).
        * Engaged, during lockout → ``0.0`` (deaf; the lockout also hard-blocks
          firing via :meth:`is_locked`).
        * Engaged, during the ``LOWSENS_S`` plateau after lockout → ``0.0``.
        * Engaged, during the ``RAMP_S`` window after the plateau → linear
          ``0.0`` → ``1.0``.
        * Engaged, after the ramp completes → ``1.0`` (normal).
        """
        t = now if now is not None else time.monotonic()
        elapsed = self._elapsed(t)
        if elapsed is None:
            return 1.0

        lockout = self.lockout_s
        lowsens = self.lowsens_s
        ramp = self.ramp_s

        # The least-sensitive floor spans the lockout AND the plateau.
        floor_end = lockout + lowsens
        if elapsed < floor_end:
            return 0.0

        ramp_end = floor_end + ramp
        if elapsed >= ramp_end:
            return 1.0

        # Inside the ramp. Guard a non-positive ramp window (env mis-tune):
        # with ramp <= 0 we'd have returned 1.0 above (floor_end == ramp_end),
        # so here ramp > 0 is guaranteed and the division is safe.
        frac = (elapsed - floor_end) / ramp
        # Clamp purely defensively; by construction frac is in [0, 1).
        if frac < 0.0:
            return 0.0
        if frac > 1.0:
            return 1.0
        return frac

    def effective_threshold(
        self, base_threshold: float, now: Optional[float] = None
    ) -> float:
        """Detection threshold the listener should use right now.

        ``base + (1 - sensitivity(now)) * MAX_THRESH_DELTA`` — i.e. the curve
        *raises* the threshold (making the detector harder to trip) by up to
        ``MAX_THRESH_DELTA`` while it is least sensitive, relaxing back to
        ``base`` as sensitivity returns to 1.0. The result is clamped strictly
        below ``_THRESHOLD_CEILING`` (0.999).

        When the curve is not engaged this returns ``base_threshold``
        unchanged — the default wake path is byte-for-byte preserved.

        Because :meth:`sensitivity` is non-decreasing as ``now`` advances, the
        returned threshold is monotonically non-increasing over time.
        """
        if not self._engaged:
            return base_threshold
        delta = (1.0 - self.sensitivity(now)) * self.max_thresh_delta
        raised = base_threshold + delta
        if raised >= _THRESHOLD_CEILING:
            return _THRESHOLD_CEILING
        return raised

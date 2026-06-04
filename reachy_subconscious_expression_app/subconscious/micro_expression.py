"""Time-based micro-expression layer (M87).

Keeps the robot *subtly alive* while a conversation transcript is updating —
a small "I'm-listening" tic every so often so it doesn't freeze into a stare
between gestures. This is DISTINCT from M78's ExpressionLLM:

  * M78 is **content-driven** — one ambient expression per N words of NEW
    transcript, so cadence tracks how much was actually said (and costs an HF
    call each time).
  * M87 (this module) is **time-driven** and **free** — a fixed minimum
    interval between tiny canned moves picked from a weighted rotation, with no
    LLM in the loop. It exists purely so a live-but-quiet stretch (the user is
    talking, the robot is merely listening) still has the occasional warm nod.

Single-owner safety (M1.7): like M78 and the conv bridge, this NEVER touches
motors and NEVER opens a connection. It only ENQUEUEs a small ``MotionDesire``
onto the desires queue; the subconscious motor-owner loop drains and plays it.

Gap-filling, not piling-on: ``step()`` only fires when the queue is idle (no
desire queued, nothing currently playing), so a micro-expression slots into a
lull and never lands on top of a real gesture.

Fully gated + fully injected: zero effect unless a conversation is live
(``engaged_fn``) and ambient motion isn't suppressed (``suppressed_fn`` — the
M86.1 guard/patrol predicate). Every dependency (clock, gates, selector) is
injected so tests are deterministic with no real randomness and no real time.
"""

from __future__ import annotations

import logging
import os
import random
from typing import Callable, Sequence

from ..schema import MotionDesire

log = logging.getLogger("subconscious.micro_expression")


# Default minimum seconds between micro-expressions. Read from the environment
# at call time (not import time) so it stays tunable without a restart. ~10 s
# reads as an unobtrusive, occasional "still here" beat rather than a fidget.
MICRO_EXPR_INTERVAL_ENV = "REACHY_MICRO_EXPR_INTERVAL_S"
DEFAULT_MICRO_EXPR_INTERVAL_S = 10.0


# Weighted rotation of small "I-am-listening" moves from the dances catalog
# (user choice 2026-06-04). Primary is the gentle ``uh_huh_tilt`` acknowledging
# tilt at weight 3; ``simple_nod`` and ``side_glance_flick`` round it out at
# weight 1 each so the same beat doesn't repeat too predictably. Exposed as a
# module constant — a list of (primitive_name, weight) — so it is tunable in one
# place. All three names are confirmed present in the live primitive registry.
MICRO_EXPRESSION_ROTATION: list[tuple[str, int]] = [
    ("uh_huh_tilt", 3),
    ("simple_nod", 1),
    ("side_glance_flick", 1),
]


def _interval_s() -> float:
    """Resolve the min-interval from env at call time; fall back on garbage."""
    try:
        return float(os.environ.get(
            MICRO_EXPR_INTERVAL_ENV, DEFAULT_MICRO_EXPR_INTERVAL_S))
    except (TypeError, ValueError):
        return DEFAULT_MICRO_EXPR_INTERVAL_S


def _default_selector(names: Sequence[str], weights: Sequence[int]) -> str:
    """Production picker: a single weighted draw via ``random.choices``.

    Tests inject a deterministic selector instead, so no real randomness ever
    runs under test. Signature mirrors what ``step()`` hands any selector:
    parallel ``names`` / ``weights`` sequences, returns one chosen name.
    """
    return random.choices(list(names), weights=list(weights), k=1)[0]


# Selector contract: given parallel (names, weights), return one chosen name.
SelectorCallable = Callable[[Sequence[str], Sequence[int]], str]


class MicroExpressionEmitter:
    """Pure, fully-injected time-based micro-expression ticker.

    Drive it by calling :meth:`step` once per host loop tick (the subconscious
    run loop ticks ~every 0.1 s). It self-throttles to the configured minimum
    interval and only acts when all gates are open, so calling it every tick is
    cheap and safe. Never raises out of :meth:`step` — a selector or enqueue
    failure is swallowed and logged so it can never crash the motor loop.

    Parameters (all injected so tests are deterministic):
        enqueue:        ``Callable[[MotionDesire], object]`` — push a desire
                        onto the desires queue (e.g. ``queue.enqueue``).
        now:            ``Callable[[], float]`` — a monotonic clock
                        (``time.monotonic``); injected as a fake in tests.
        engaged_fn:     ``Callable[[], bool]`` — True while a conversation is
                        live (we wire the M62 conv-activity heartbeat).
        suppressed_fn:  ``Callable[[], bool]`` — True to stand down (the M86.1
                        guard/ambient-suppression predicate). Default: never.
        queue_idle_fn:  ``Callable[[], bool]`` — True when nothing is queued or
                        currently playing, so micro-expressions only fill gaps.
        selector:       :data:`SelectorCallable` — picks one primitive from the
                        weighted rotation. Default uses ``random.choices``;
                        tests inject a deterministic one.
        rotation:       the weighted ``[(name, weight), ...]`` rotation;
                        defaults to :data:`MICRO_EXPRESSION_ROTATION`.

    The first :meth:`step` only seeds the internal ``last`` timestamp and does
    NOT fire, so the robot doesn't twitch the instant the service starts.
    """

    def __init__(
        self,
        *,
        enqueue: Callable[[MotionDesire], object],
        now: Callable[[], float],
        engaged_fn: Callable[[], bool],
        queue_idle_fn: Callable[[], bool],
        suppressed_fn: Callable[[], bool] | None = None,
        selector: SelectorCallable | None = None,
        rotation: Sequence[tuple[str, int]] | None = None,
    ) -> None:
        self._enqueue = enqueue
        self._now = now
        self._engaged_fn = engaged_fn
        self._queue_idle_fn = queue_idle_fn
        self._suppressed_fn = suppressed_fn or (lambda: False)
        self._selector = selector or _default_selector
        self._rotation = list(rotation if rotation is not None
                              else MICRO_EXPRESSION_ROTATION)
        # None until the first step() seeds it. Seeding on first call (rather
        # than at construction with self._now()) keeps construction clock-free
        # and means the interval is measured from when stepping actually began.
        self._last: float | None = None

    def step(self) -> None:
        """One gated, throttled check. Fire at most one micro-expression.

        Does exactly one thing when every gate is open and the interval has
        elapsed: pick a primitive from the weighted rotation and enqueue a small
        ambient ``MotionDesire`` carrying it, then re-anchor the throttle.
        Otherwise it is a no-op. Never raises.
        """
        try:
            now = self._now()

            # First call ever: seed the throttle anchor and bail, so we never
            # fire instantly at startup. The next call is the earliest we could.
            if self._last is None:
                self._last = now
                return

            # Cheapest / most-likely-to-close gates first. engaged + not
            # suppressed + queue idle is the whole "should I even consider it"
            # question; the interval is the throttle.
            if not self._engaged_fn():
                return
            if self._suppressed_fn():
                return
            if not self._queue_idle_fn():
                return
            if (now - self._last) < _interval_s():
                return

            names = [name for name, _w in self._rotation]
            weights = [w for _n, w in self._rotation]
            picked = self._selector(names, weights)

            desire = MotionDesire(
                source="ambient",
                intent="acknowledge",
                prosody="warm",
                intensity=0.2,
                duration_hint_s=0.6,
                primitives=[picked],
            )
            self._enqueue(desire)
            # Anchor from the moment we fired so the next one is a full interval
            # away regardless of how long the enqueue took.
            self._last = now
            log.debug("micro-expression enqueued: %s", picked)
        except Exception:
            # A selector / enqueue / schema failure must NEVER crash the motor
            # loop. Swallow + log; the next tick simply tries again. We do not
            # advance ``_last`` on failure so a transient hiccup doesn't also
            # cost a full interval of silence.
            log.exception("micro-expression step failed (non-fatal)")

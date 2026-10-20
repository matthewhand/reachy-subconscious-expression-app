"""Time-based micro-expression layer (M87).

Keeps the robot *subtly alive* while a conversation transcript is updating —
a small "I'm-listening" tic every so often so it doesn't freeze into a stare
between gestures. This is DISTINCT from M78's ExpressionLLM:

  * M78 is **content-driven** — one ambient expression per N words of NEW
    transcript, so cadence tracks how much was actually said (and costs an HF
    call each time).
  * M87 (this module) is **time-driven** and **free** — a small generated
    head-only nod (issue #77) on a 20–30 s quiet gap, with no LLM in the loop.
    It exists purely so a live-but-quiet stretch (the user is talking, the
    robot is merely listening) still has the occasional warm nod. Suppressed
    while the robot is speaking.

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

Issue #77: the mood-aware Settings toggle is still persisted, but it no
longer drives the pick — full emotion/dance clips at intensity 0.2 were
shaking the antennas. The fire is always ``micro_head``. Still enqueue-only
(M1.7 untouched).
"""

from __future__ import annotations

import logging
import os
import random
from pathlib import Path
from typing import Callable, Sequence

from ..core.schema import MotionDesire
from ..core.state_paths import persistent_path
from ..motion.micro import MICRO_HEAD_PRIMITIVE

log = logging.getLogger("subconscious.micro_expression")


# Default minimum seconds between micro-expressions. Read from the environment
# at call time (not import time) so it stays tunable without a restart.
# Issue #77: 20–30 s quiet gap so ambient clips are not nearly back-to-back.
MICRO_EXPR_INTERVAL_ENV = "REACHY_MICRO_EXPR_INTERVAL_S"
DEFAULT_MICRO_EXPR_INTERVAL_S = 25.0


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


# ---- M27 follow-up: mood-aware pick toggle (persistent, default-OFF) -------
#
# Default OFF, deliberately: the rotation above was the user's explicit pick
# (M87, 2026-06-04 — "uh_huh_tilt primary"), not a stopgap, and the operator
# pattern for new runtime behaviours on this robot is opt-in (the antenna
# noise-follow toggle was flipped to default-off on operator request; the
# Behaviours-tab toggles all ship off). Flipping the body's listening tics to
# the mood pool is a behaviour change an operator should choose, not inherit.
# Same file-backed pattern as antenna.enabled() (the registry-bool precedent):
# missing/unreadable file == OFF; only an explicit on/1/true/yes enables. The
# file is read at fire time (at most once per interval), so a Settings-page
# flip in the WebUI sidecar process takes effect in the body service without
# a restart.
MICRO_EXPR_MOOD_FILE: Path = persistent_path(
    "REACHY_MICRO_EXPR_MOOD_FILE", "micro-expr-mood")


def mood_aware_enabled() -> bool:
    """Whether micro-expression picks follow the live M27 mood. Default-OFF:
    a missing/unreadable file means OFF — the operator opts in from the
    Settings page (or by writing "on" to the file)."""
    try:
        raw = MICRO_EXPR_MOOD_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return False
    except Exception:
        log.debug("mood_aware_enabled() read failed", exc_info=True)
        return False
    return raw in ("on", "1", "true", "yes")  # anything else -> off


def set_mood_aware_enabled(value: bool) -> None:
    """Persist the toggle. Atomic write (tmp + os.replace) — same pattern as
    ``antenna.set_enabled`` / ``hud.set_enabled``."""
    v = "on" if value else "off"
    MICRO_EXPR_MOOD_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MICRO_EXPR_MOOD_FILE.with_suffix(
        MICRO_EXPR_MOOD_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, MICRO_EXPR_MOOD_FILE)


def _default_mood_snapshot():
    """Production mood read: the live M27 singleton, decayed to now.

    Imported lazily so this module stays import-light and a mood_state
    problem surfaces (and is swallowed) at pick time, not import time.
    """
    from ..expression.mood_state import default_state
    return default_state().snapshot()


def _default_mood_pool(mood) -> list[str]:
    """Production pool: the M27 static foundation's mood->primitives ranking."""
    from ..expression.primitive_tags import pool_for_mood
    return list(pool_for_mood(mood))


def _interval_s() -> float:
    """Resolve the min-interval from env at call time; fall back on garbage."""
    try:
        return float(os.environ.get(
            MICRO_EXPR_INTERVAL_ENV, DEFAULT_MICRO_EXPR_INTERVAL_S))
    except (TypeError, ValueError):
        return DEFAULT_MICRO_EXPR_INTERVAL_S


def _default_speaking() -> bool:
    """True while the guardian reports SPEAKING (TTS in flight)."""
    try:
        from ..core.live_contracts import read_guardian_state
        snap = read_guardian_state() or {}
        return str(snap.get("state") or "").upper() == "SPEAKING"
    except Exception:
        return False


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

    Mood-aware mode (M27 follow-up; every hook injectable, all defaults are
    the live production wiring):
        mood_aware_fn:    ``Callable[[], bool]`` — gate for the mood-aware
                          pick path. Default :func:`mood_aware_enabled` (the
                          persistent registry toggle, default OFF).
        mood_snapshot_fn: ``Callable[[], MoodAxes]`` — read the live mood.
                          Default: ``mood_state.default_state().snapshot()``.
        mood_pool_fn:     ``Callable[[MoodAxes], list[str]]`` — mood →
                          candidate primitives. Default ``pool_for_mood``.
        rng:              ``random.Random`` handed to the M66 recency
                          weighted pick so tests seed the draw. Default None
                          (module-level randomness inside ``recency``).

    Any failure anywhere in the mood path (gate read, snapshot, pool,
    recency draw) silently falls back to the rotation pick — the exact M87
    behaviour — so the mood layer can never cost a beat, let alone crash
    the motor loop.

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
        mood_aware_fn: Callable[[], bool] | None = None,
        mood_snapshot_fn: Callable[[], object] | None = None,
        mood_pool_fn: Callable[[object], Sequence[str]] | None = None,
        rng: random.Random | None = None,
        speaking_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._enqueue = enqueue
        self._now = now
        self._engaged_fn = engaged_fn
        self._queue_idle_fn = queue_idle_fn
        self._suppressed_fn = suppressed_fn or (lambda: False)
        self._selector = selector or _default_selector
        self._rotation = list(rotation if rotation is not None
                              else MICRO_EXPRESSION_ROTATION)
        self._mood_aware_fn = mood_aware_fn or mood_aware_enabled
        self._mood_snapshot_fn = mood_snapshot_fn or _default_mood_snapshot
        self._mood_pool_fn = mood_pool_fn or _default_mood_pool
        self._rng = rng
        self._speaking_fn = speaking_fn or _default_speaking
        # None until the first step() seeds it. Seeding on first call (rather
        # than at construction with self._now()) keeps construction clock-free
        # and means the interval is measured from when stepping actually began.
        self._last: float | None = None

    def note_activity(self, when: float | None = None) -> None:
        """A desire just finished playing: restart the quiet-gap clock.

        Motor-whine fix: the interval used to run from the previous FIRE, so
        a 3-6 s recorded clip left only ~5 s of stillness before the next one
        (live: motors streaming ~45% of every chat). Anchoring on the end of
        the last motion makes the interval a real quiet gap. Never raises."""
        try:
            if self._last is not None:
                self._last = self._now() if when is None else float(when)
        except Exception:
            log.debug("micro-expression note_activity failed", exc_info=True)

    def _speaking(self) -> bool:
        """Is the robot currently speaking? A broken probe reads as not speaking."""
        try:
            return bool(self._speaking_fn())
        except Exception:
            log.debug("speaking_fn failed; treating as not speaking",
                      exc_info=True)
            return False

    def _mood_aware(self) -> bool:
        """Is the mood-aware pick path enabled? A broken gate reads as OFF."""
        try:
            return bool(self._mood_aware_fn())
        except Exception:
            log.debug("mood-aware gate read failed; rotation pick",
                      exc_info=True)
            return False

    def _mood_pick(self) -> str | None:
        """One mood-pool pick composed with the M66 recency weights.

        Returns the chosen primitive name, or None to fall back to the
        rotation: on a mood-read failure, an empty pool, or any error in the
        recency draw (``recency.weighted_pick`` itself already degrades to a
        uniform draw before we'd ever see most failures). Never raises.
        """
        try:
            mood = self._mood_snapshot_fn()
            pool = list(self._mood_pool_fn(mood))
            if not pool:
                return None
            # Reuse the M66 helper: one recency-decayed weighted draw.
            # kind=None sums dance + emotion loads — the mood pool mixes both.
            from ..expression import recency
            return recency.weighted_pick(pool, kind=None, rng=self._rng)
        except Exception:
            log.debug("mood-aware pick failed; rotation fallback",
                      exc_info=True)
            return None

    def step(self) -> None:
        """One gated, throttled check. Fire at most one micro-expression.

        Does exactly one thing when every gate is open and the interval has
        elapsed: pick a primitive (from the live mood's recency-weighted pool
        when the M27 mood-aware toggle is on, else from the weighted rotation)
        and enqueue a small ambient ``MotionDesire`` carrying it, then
        re-anchor the throttle. Otherwise it is a no-op. Never raises.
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
            if self._speaking():
                return
            if not self._queue_idle_fn():
                # Something is queued / playing: the quiet gap starts after it.
                self._last = now
                return
            if (now - self._last) < _interval_s():
                return

            # Issue #77: always the small generated head-only nod, regardless
            # of the mood-aware toggle (which used to pull full emotion/dance
            # clips and shake the antennas). Rotation / mood-pool helpers stay
            # for the Settings toggle but no longer drive the motor pick.
            picked = MICRO_HEAD_PRIMITIVE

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

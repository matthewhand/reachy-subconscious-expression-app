"""Guard-mode patrol controller — pure, injected, single-step sweep logic.

Gated behind Guard mode; nothing here runs unless the guardian opts in, and
it never changes default behaviour when guard mode is off.

The controller owns NO robot connection and NO thread of its own. The
guardian drives it one `step()` at a time on the single motor-owner thread,
sleeping the controller's `delay` between steps. Every side-effecting action
(panning, capturing, detecting, announcing, tracking, playing a primitive,
sleeping, reading the clock) is supplied by INJECTION so the logic is fully
deterministic and unit-testable with fakes — and so it can never construct a
second ReachyMini connection.

Behaviour summary:

  * SWEEP — pan through an ordered plan of look positions (left … right and
    back). Each cycle with no detection advances one position.
  * EXPONENTIAL BACKOFF — the delay between patrol moves grows as
    `base_delay * 2 ** exponent`, capped at `ONE_DAY_S`, where the exponent
    only starts climbing AFTER a full sweep pass has completed (see below).
    `idle_cycles` increments every detection-free cycle and resets to 0 on any
    detection, so a quiet room slows the patrol down to roughly once per day.
  * BRISK FIRST PASS — a fresh engage (or any reset-on-detection) runs a
    COMPLETE sweep pass — every look position visited once — at the brisk
    settle cadence (≈`base_delay` apart) BEFORE the inter-move backoff starts
    growing. The backoff exponent is `max(0, idle_cycles - brisk_sweep_len)`,
    so the first `brisk_sweep_len` detection-free cycles stay at `base_delay`
    (the operator actually SEES the robot complete one watchful sweep), and
    only a sustained idle past that ramps the delay toward the daily cap.
    `brisk_sweep_len` defaults to the length of the sweep plan.
  * SIGH / IDLE EXPRESSION — every Nth detection-free cycle the controller
    plays a calm, watchful idle primitive (name injected; there is no literal
    "sigh" primitive).
  * TRACKING — on a detection the controller announces a summary, tracks the
    best detection and enters tracking mode. While tracking it re-captures +
    re-detects and keeps calling `track()` on the matching item; if the item
    is gone for K consecutive cycles it drops back to sweeping.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence

log = logging.getLogger("guard.patrol")


# Spoken on the FIRST sighting of an intruder (one is chosen at random each
# time the patrol locks on). ``{label}`` / ``{n}`` are filled in where present;
# phrases without them are used verbatim. Operator-overridable via the
# ``alert_phrases`` injection.
DEFAULT_ALERT_PHRASES: tuple[str, ...] = (
    "Intruder detected. Red alert. Red alert.",
    "Alert. I see a {label}.",
    "Security warning. There is a {label} in the room.",
    "Halt. I have spotted a {label}.",
    "Red alert. Movement detected.",
    "Attention. A {label} has entered my watch.",
    "Intruder alert. Stand by.",
    "Warning. Unidentified {label} in range.",
)

# Alert-appropriate emotion primitives (the ("alert", *) intents from
# primitives.py — all known-valid names in the live emotions library). One is
# played at random when the patrol locks on. Operator-overridable via the
# ``alert_emotions`` injection.
DEFAULT_ALERT_EMOTIONS: tuple[str, ...] = (
    "surprised1",
    "surprised2",
    "fear1",
    "irritated1",
    "attentive1",
)


# Hard cap on the inter-move backoff delay. A perfectly quiet room must not
# wedge the patrol forever, but it should idle down to roughly once a day so
# the robot isn't sweeping pointlessly through the night.
ONE_DAY_S: float = 86400.0


class Detection(Protocol):
    """Minimal structural contract for a vision detection.

    The real vision backend supplies richer objects; the controller only
    needs an identity (`label`) and a ranking score (`confidence`). Anything
    with these two attributes works, so tests can use a tiny dataclass.

    NOTE: the attribute is ``confidence`` to MATCH ``guard.vision.Detection``
    exactly. It was once ``score`` here while the real object used
    ``confidence`` — the mismatch made ``_best`` raise ``AttributeError`` on
    every real detection (the patrol step caught it and moved on, so frames
    were still labelled by the gallery but were NEVER announced or tracked).
    The test fake MUST mirror this field; ``test_guard_patrol`` asserts it does.
    """

    label: str
    confidence: float


# A single look position: (body_yaw_rad, head_tilt_hint). The head hint is an
# opaque string ("level", "up", "down", …) that the guardian translates into a
# 4x4 head pose; the controller treats it as a pure label.
LookPosition = tuple[float, str]


def build_sweep_plan(
    yaw_extent: float = 0.6,
    head_tilt: str = "level",
) -> list[LookPosition]:
    """Build the default ordered sweep plan.

    Goes left → left-far → center → right → right-far, then reverses back
    through right → center → left so the body doesn't snap across its whole
    range between cycles. `yaw_extent` parameterises the far edges (rad);
    `head_tilt` is the head hint applied at every position.
    """
    far = yaw_extent
    near = yaw_extent / 2.0
    forward = [
        (near, head_tilt),    # left
        (far, head_tilt),     # left-far
        (0.0, head_tilt),     # center
        (-near, head_tilt),   # right
        (-far, head_tilt),    # right-far
    ]
    # Reverse leg (skip the endpoints we'd otherwise repeat back-to-back).
    reverse = [
        (-near, head_tilt),   # right
        (0.0, head_tilt),     # center
    ]
    return forward + reverse


@dataclass
class PatrolController:
    """One-patrol-step-at-a-time controller, driven by the guardian.

    All robot interaction is injected. See module docstring for behaviour.

    Args:
        pan_to: move the body/head — pan_to(body_yaw_rad, head_pose_or_none,
            duration_s). The controller passes the head *hint* string through
            as `head_pose_or_none`; the guardian's adapter turns it into a 4x4
            pose (or None to leave the head where it is).
        capture_frame: grab one camera frame — capture_frame() -> frame.
        detect: run detection on a frame — detect(frame) -> list[Detection].
        announce: speak/log a short summary — announce(text).
        track: keep the given detection centred — track(detection).
        play_primitive: play a motion primitive by name — play_primitive(name).
        sleep: blocking sleep used for settle time — sleep(seconds). Injected
            so tests run instantly and the controller stays deterministic.
        now: monotonic clock — now() -> float. Injected for testability.
        sweep_plan: ordered look positions. Defaults to build_sweep_plan().
        settle_s: settle time after a pan before capturing (default 2.0).
        base_delay: base inter-move delay for the backoff (default 2.0).
        sigh_every: play the idle primitive every Nth idle cycle (default 10).
        idle_primitive: primitive name for the watchful idle expression
            (default "attentive1"; the integrator passes the real name).
        track_lost_k: drop back to sweeping after the tracked item is absent
            this many consecutive cycles (default 3).
        brisk_sweep_len: how many detection-free cycles run at the brisk base
            cadence before the inter-move backoff exponent starts growing —
            i.e. the length of the first full sweep pass. ``None`` (default)
            resolves to ``len(sweep_plan)`` in ``__post_init__`` so a fresh
            engage always completes one visible pass at base cadence. Set 0 to
            disable the brisk window (raw exponential backoff from cycle 1).
    """

    pan_to: Callable[[float, Optional[object], float], None]
    capture_frame: Callable[[], object]
    detect: Callable[[object], Sequence[Detection]]
    announce: Callable[[str], None]
    track: Callable[[Detection], None]
    play_primitive: Callable[[str], None]
    sleep: Callable[[float], None]
    now: Callable[[], float]

    sweep_plan: list[LookPosition] = field(default_factory=build_sweep_plan)
    settle_s: float = 2.0
    base_delay: float = 2.0
    sigh_every: int = 10
    idle_primitive: str = "attentive1"
    track_lost_k: int = 3
    # None => resolved to len(sweep_plan) in __post_init__ (one full pass at
    # brisk cadence before the backoff exponent climbs). 0 disables the window.
    brisk_sweep_len: Optional[int] = None
    # When set, tracking is given up after this many SECONDS without a match
    # (wall-clock via ``now()``) instead of after ``track_lost_k`` misses — so the
    # guard head-tracks a person for a few MINUTES regardless of detection
    # cadence. None = use the cycle-based ``track_lost_k``.
    track_lost_timeout_s: Optional[float] = None
    # Optional spoken line when tracking ends + the patrol resumes (e.g.
    # "All clear, resuming patrol."). None = resume silently.
    track_return_announce: Optional[str] = None
    # Intruder-alert flavour, all injected so behaviour is configurable + tests
    # stay deterministic:
    #   alert_phrases  — pool of spoken alert lines (one chosen per lock-on).
    #   alert_emotions — pool of emotion-primitive names to express on lock-on.
    #   play_emotion   — plays a named emotion DIRECTLY (the guard's patrol
    #                    thread is the sole motor driver; the enqueue path is a
    #                    no-op while the subconscious is motor-paused). None =
    #                    no emotion (e.g. in unit tests that don't inject one).
    #   choose         — pick one element from a sequence. Defaults to
    #                    random.choice; tests inject a deterministic picker.
    alert_phrases: Sequence[str] = DEFAULT_ALERT_PHRASES
    alert_emotions: Sequence[str] = DEFAULT_ALERT_EMOTIONS
    play_emotion: Optional[Callable[[str], None]] = None
    choose: Callable[[Sequence[Any]], Any] = random.choice
    # M98 — intruder light alarm. Fired ONCE per lock-on (in _on_detection,
    # alongside announce + emotion), so it is naturally debounced to one alarm
    # per detection burst — _on_detection runs only on the sweep->tracking
    # transition, NOT every tracking frame while the same person stays in view.
    # The sink launches the whole-house strobe on a daemon thread and returns
    # immediately (guard.light_alarm.trigger_alarm); a failure must never wedge
    # the patrol or block the alert/expression. None (default + most unit tests)
    # = no light alarm, so existing behaviour is byte-for-byte unchanged.
    trigger_light_alarm: Optional[Callable[[], None]] = None
    # ---- operator controls (guard.settings) ------------------------------
    # When False, a person/animal lock-on announces + tracks but plays NO
    # expressive alert emotion/"dance". Default True keeps the expressive burst.
    express_on_detection: bool = True
    # How the eligible ``alert_emotions`` are picked on each lock-on:
    #   "random"     — one chosen via ``choose`` (the default flavour).
    #   "sequential" — cycle through ``alert_emotions`` in order across lock-ons
    #                  (deterministic rotation, wrapping at the end).
    express_order: str = "random"
    # When True (and ``center_to_neutral`` is injected), each sweep step that
    # lands on the centre position resets the robot to a clean neutral posture
    # (head up, antennas raised slightly, facing forward) BEFORE capture/detect
    # — so a long patrol keeps "standing up straight" instead of drifting. The
    # plain ``pan_to`` is used for every non-centre position. Default False so
    # existing behaviour (and unit tests) are unchanged unless wired.
    stand_up_straight: bool = False
    center_to_neutral: Optional[Callable[[], None]] = None
    # ---- M99 guard vision DEEP PASS --------------------------------------
    # deep_pass — best-effort hook fired on a detector hit that's worth the
    #   expensive LLM-vision pass: deep_pass(detections) -> None. The injected
    #   closure (guardian) sends the frame to the configured endpoint and writes
    #   the detector+LLM consensus to the gallery sidecar. None (default + unit
    #   tests) = NO deep pass: the patrol is detector-only, unchanged. A failure
    #   is swallowed so a deep pass can NEVER wedge the patrol or disturb the
    #   M98 alarm / alert / expression in _on_detection.
    deep_pass: Optional[Callable[[Sequence[Detection]], None]] = None
    # is_deep_pass_worthy — predicate deciding whether a frame's detections
    #   warrant the deep pass (e.g. a 'quiet'-only frame — a parked car — is NOT
    #   worthy). None defaults to "every hit is worthy". The guardian injects
    #   guard.vision.is_deep_pass_candidate so operator-quieted labels defer.
    is_deep_pass_worthy: Optional[Callable[[Sequence[Detection]], bool]] = None
    # deep_pass_per_sweep — BUDGET: at most this many deep passes per sweep pass
    #   (env REACHY_VISION_DEEPPASS_PER_SWEEP, default ~3 in the guardian). The
    #   counter resets when the sweep wraps back to its first position, so a busy
    #   scene can't fire an unbounded number of (costly, network) deep passes.
    #   0 disables the deep pass entirely regardless of the deep_pass hook.
    deep_pass_per_sweep: int = 3

    # ---- mutable patrol state (not constructor args) ---------------------
    _pos_index: int = field(default=0, init=False)
    # M99 — deep passes spent in the CURRENT sweep pass (reset on wrap).
    _deep_pass_count: int = field(default=0, init=False)
    idle_cycles: int = field(default=0, init=False)
    tracking: bool = field(default=False, init=False)
    _tracked_label: Optional[str] = field(default=None, init=False)
    _lost_cycles: int = field(default=0, init=False)
    # Wall-clock time of the last successful track match — drives the
    # time-based lost timeout when ``track_lost_timeout_s`` is set.
    _last_match_t: float = field(default=0.0, init=False)
    # Rotation cursor for ``express_order == "sequential"``.
    _emotion_seq: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if not self.sweep_plan:
            raise ValueError("sweep_plan must contain at least one position")
        if self.sigh_every < 1:
            raise ValueError("sigh_every must be >= 1")
        if self.track_lost_k < 1:
            raise ValueError("track_lost_k must be >= 1")
        # Resolve the brisk-pass window now that sweep_plan is known. A field
        # default_factory can't read another field, so we default it here to
        # "one full pass". A negative value is meaningless; clamp to 0.
        if self.brisk_sweep_len is None:
            self.brisk_sweep_len = len(self.sweep_plan)
        elif self.brisk_sweep_len < 0:
            self.brisk_sweep_len = 0
        # A negative deep-pass budget is meaningless; clamp to 0 (disabled).
        if self.deep_pass_per_sweep < 0:
            self.deep_pass_per_sweep = 0

    # ---- backoff ---------------------------------------------------------

    @property
    def delay(self) -> float:
        """Current inter-move delay (seconds) the guardian should sleep.

        Grows as base_delay * 2 ** exponent, capped at ONE_DAY_S, where
        ``exponent = max(0, idle_cycles - brisk_sweep_len)``. The subtraction is
        the brisk-first-pass gate: the first ``brisk_sweep_len`` detection-free
        cycles (one full sweep pass) stay at ``base_delay`` so the operator sees
        a complete watchful sweep before the patrol relaxes; only a sustained
        idle past that ramps toward the daily cap (≈16 cycles after the pass
        with base 2.0). Any detection resets ``idle_cycles`` to 0, so the next
        engage starts brisk again. The exponent is bounded before shifting so a
        long idle streak can never overflow into a huge float.
        """
        # Hold at base cadence until a full sweep pass has completed, THEN start
        # doubling. brisk_sweep_len is resolved to an int in __post_init__.
        exp = max(0, self.idle_cycles - int(self.brisk_sweep_len or 0))
        # Once base * 2**n would exceed the cap there's no point computing the
        # full product — clamp the exponent first to avoid runaway values.
        # base_delay * 2**exp <= ONE_DAY_S  =>  exp <= log2(ONE_DAY_S/base).
        # Cheap guard: cap exp at 64, then min() the result against the cap.
        if exp > 64:
            return ONE_DAY_S
        return min(self.base_delay * (2.0 ** exp), ONE_DAY_S)

    # ---- public API ------------------------------------------------------

    def step(self) -> None:
        """Run exactly one patrol cycle.

        In tracking mode this re-captures + re-detects and keeps tracking the
        item (or drops back to sweeping after `track_lost_k` misses). In sweep
        mode it pans to the next position, settles, captures and detects;
        detections enter tracking mode, otherwise the patrol advances and the
        backoff/idle counters tick.
        """
        if self.tracking:
            self._step_tracking()
        else:
            self._step_sweep()

    @property
    def current_position(self) -> LookPosition:
        """The sweep position step() will pan to next (sweep mode)."""
        return self.sweep_plan[self._pos_index]

    # ---- internals -------------------------------------------------------

    def _best(self, detections: Sequence[Detection]) -> Detection:
        """Highest-confidence detection (ties resolved by first occurrence).

        ``confidence`` (NOT ``score``) to match ``guard.vision.Detection`` — see
        the Detection Protocol note. A wrong field name here raises on every real
        detection and silently suppresses all announcements.
        """
        return max(detections, key=lambda d: d.confidence)

    def _alert_text(self, detections: Sequence[Detection]) -> str:
        """A randomly-chosen intruder-alert line for this sighting.

        Picks one phrase from ``alert_phrases`` and fills in ``{label}`` (the
        best detection's label) / ``{n}`` (how many things were seen) where the
        phrase uses them; phrases without placeholders are spoken verbatim.
        """
        best = self._best(detections)
        phrases = list(self.alert_phrases) or ["Intruder detected."]
        phrase = self.choose(phrases)
        try:
            return phrase.format(label=best.label, n=len(detections))
        except Exception:  # noqa: BLE001 — a stray brace must never wedge the alert
            return phrase

    def _step_sweep(self) -> None:
        """One sweep cycle: pan → settle → capture → detect.

        When ``stand_up_straight`` is on and this step lands on the centre
        position, the robot first assumes a clean neutral posture (head up,
        antennas raised slightly, facing forward) via the injected
        ``center_to_neutral`` instead of a bare pan — so the patrol re-squares
        itself each time it crosses centre, BEFORE any capture/detect or the
        moves that follow. Every non-centre position pans as normal.
        """
        body_yaw, head_hint = self.sweep_plan[self._pos_index]
        if (
            self.stand_up_straight
            and self.center_to_neutral is not None
            and abs(body_yaw) < 1e-9
        ):
            self.center_to_neutral()
        else:
            self.pan_to(body_yaw, head_hint, self.settle_s)
        self.sleep(self.settle_s)
        frame = self.capture_frame()
        detections = list(self.detect(frame))

        if detections:
            # M99 — fire the deep pass FIRST (best-effort, budgeted), so the
            # gallery sidecar gets the detector+LLM consensus, then lock on. The
            # deep pass is OFF the alert path: a failure here never reaches the
            # announce/emotion/alarm in _on_detection (which fires unchanged).
            self._maybe_deep_pass(detections)
            self._on_detection(detections)
            return

        # Nothing seen — idle bookkeeping, then advance the sweep.
        self.idle_cycles += 1
        if self.idle_cycles % self.sigh_every == 0:
            self.play_primitive(self.idle_primitive)
        self._advance_position()

    def _step_tracking(self) -> None:
        """One tracking cycle: re-capture, keep tracking the item if present."""
        frame = self.capture_frame()
        detections = list(self.detect(frame))
        match = self._match_tracked(detections)

        if match is not None:
            self._lost_cycles = 0
            self._last_match_t = self.now()
            self.idle_cycles = 0
            self.track(match)
            return

        # Item not in this frame — decide whether to give up. With a
        # ``track_lost_timeout_s`` (the guard's "track for a few minutes" mode)
        # we give up only after that wall-clock window without a match; else we
        # fall back to the cycle-based ``track_lost_k`` miss count.
        self._lost_cycles += 1
        if self.track_lost_timeout_s is not None:
            lost = (self.now() - self._last_match_t) >= self.track_lost_timeout_s
        else:
            lost = self._lost_cycles >= self.track_lost_k
        if lost:
            log.debug("tracked %r lost — back to sweep", self._tracked_label)
            self._exit_tracking()

    def _on_detection(self, detections: Sequence[Detection]) -> None:
        """Lock on to the best detection: sound a random alert, express a
        random alert emotion, then enter head-tracking + reset backoff.

        Order matters: ANNOUNCE first (so the alert leads), then the emotion
        (a brief expressive burst this patrol thread plays directly — it is the
        sole motor driver in guard, so this is race-free), then start tracking.
        Sweeping stops the instant ``tracking`` is set (#3a: motors only track,
        no more panning) until the lost-timeout brings us back to patrol.
        """
        best = self._best(detections)
        self.announce(self._alert_text(detections))
        self._play_alert_emotion()
        self._fire_light_alarm()
        self.track(best)
        self.tracking = True
        self._tracked_label = best.label
        self._lost_cycles = 0
        self._last_match_t = self.now()  # start the lost-timeout clock
        self.idle_cycles = 0  # any detection resets the backoff schedule

    def _play_alert_emotion(self) -> None:
        """Express one random alert emotion on lock-on (best-effort).

        No-op when the operator has turned ``express_on_detection`` off, or
        unless both an ``alert_emotions`` pool and a ``play_emotion`` sink are
        injected. Any failure to play is swallowed — an expressive flourish must
        never wedge or crash the patrol.
        """
        if not self.express_on_detection:
            return
        if not (self.play_emotion and self.alert_emotions):
            return
        pool = list(self.alert_emotions)
        if self.express_order == "sequential":
            # Deterministic rotation through the eligible pool, wrapping at the
            # end. The cursor persists across lock-ons so consecutive sightings
            # cycle rather than repeat.
            name = pool[self._emotion_seq % len(pool)]
            self._emotion_seq += 1
        else:
            name = self.choose(pool)
        try:
            self.play_emotion(name)
        except Exception:  # noqa: BLE001 — expression is a nicety, never load-bearing
            log.debug("guard alert emotion %r failed (non-fatal)", name, exc_info=True)

    def _fire_light_alarm(self) -> None:
        """M98 — fire the intruder light alarm on lock-on (best-effort).

        No-op unless a ``trigger_light_alarm`` sink is injected (None in unit
        tests + when the M98 flag is off, so existing behaviour is unchanged).
        Fired once per lock-on (debounced to one alarm per detection burst).
        The sink itself launches the strobe on a daemon thread and returns
        immediately; any failure here is swallowed so the alarm can NEVER wedge
        the patrol or block the alert/expression that already fired above.
        """
        if self.trigger_light_alarm is None:
            return
        try:
            self.trigger_light_alarm()
        except Exception:  # noqa: BLE001 — the alarm must never wedge the patrol
            log.debug("guard light alarm trigger failed (non-fatal)", exc_info=True)

    def _match_tracked(
        self, detections: Sequence[Detection]
    ) -> Optional[Detection]:
        """Best detection matching the tracked label, or None if absent."""
        candidates = [d for d in detections if d.label == self._tracked_label]
        if not candidates:
            return None
        return self._best(candidates)

    def _exit_tracking(self) -> None:
        """Leave tracking mode and resume sweeping (announcing the return if a
        ``track_return_announce`` line is configured)."""
        if self.track_return_announce:
            try:
                self.announce(self.track_return_announce)
            except Exception:  # noqa: BLE001 — an announce hiccup must not wedge the patrol
                log.debug("track-return announce failed (non-fatal)", exc_info=True)
        self.tracking = False
        self._tracked_label = None
        self._lost_cycles = 0

    def _maybe_deep_pass(self, detections: Sequence[Detection]) -> None:
        """M99 — run the deep pass on a detector hit, budgeted + best-effort.

        No-op unless a ``deep_pass`` hook is injected AND the per-sweep budget
        (``deep_pass_per_sweep``) has room AND the hit is deep-pass-worthy (a
        'quiet'-only frame defers). The count is per sweep pass and resets when
        the sweep wraps (see :meth:`_advance_position`). Any failure is
        swallowed — the deep pass must NEVER wedge the patrol or disturb the
        alert/expression/alarm that follows in ``_on_detection``."""
        if self.deep_pass is None or self.deep_pass_per_sweep <= 0:
            return
        if self._deep_pass_count >= self.deep_pass_per_sweep:
            return
        worthy = self.is_deep_pass_worthy
        if worthy is not None:
            try:
                if not worthy(detections):
                    return  # quiet-only (e.g. a parked car) — defer, no deep pass
            except Exception:  # noqa: BLE001 — a broken predicate must not wedge the patrol
                log.debug("guard deep-pass worthiness check failed (non-fatal)",
                          exc_info=True)
                return
        self._deep_pass_count += 1
        try:
            self.deep_pass(detections)
        except Exception:  # noqa: BLE001 — the deep pass must never wedge the patrol
            log.debug("guard deep pass failed (non-fatal)", exc_info=True)

    def _advance_position(self) -> None:
        """Move to the next sweep position, wrapping at the end.

        M99 — the per-sweep deep-pass budget resets when the sweep WRAPS back to
        its first position, so each fresh pass gets a clean budget."""
        self._pos_index = (self._pos_index + 1) % len(self.sweep_plan)
        if self._pos_index == 0:
            self._deep_pass_count = 0

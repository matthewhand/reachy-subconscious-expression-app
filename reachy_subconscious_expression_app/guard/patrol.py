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
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Sequence

log = logging.getLogger("guard.patrol")


# Hard cap on the inter-move backoff delay. A perfectly quiet room must not
# wedge the patrol forever, but it should idle down to roughly once a day so
# the robot isn't sweeping pointlessly through the night.
ONE_DAY_S: float = 86400.0


class Detection(Protocol):
    """Minimal structural contract for a vision detection.

    The real vision backend supplies richer objects; the controller only
    needs an identity (`label`) and a ranking score (`score`). Anything with
    these two attributes works, so tests can use a tiny dataclass.
    """

    label: str
    score: float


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

    # ---- mutable patrol state (not constructor args) ---------------------
    _pos_index: int = field(default=0, init=False)
    idle_cycles: int = field(default=0, init=False)
    tracking: bool = field(default=False, init=False)
    _tracked_label: Optional[str] = field(default=None, init=False)
    _lost_cycles: int = field(default=0, init=False)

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
        """Highest-scoring detection (ties resolved by first occurrence)."""
        return max(detections, key=lambda d: d.score)

    def _summary(self, detections: Sequence[Detection]) -> str:
        """Short spoken summary of what was seen."""
        best = self._best(detections)
        n = len(detections)
        if n == 1:
            return f"I see a {best.label}."
        return f"I see {n} things — closest is a {best.label}."

    def _step_sweep(self) -> None:
        """One sweep cycle: pan → settle → capture → detect."""
        body_yaw, head_hint = self.sweep_plan[self._pos_index]
        self.pan_to(body_yaw, head_hint, self.settle_s)
        self.sleep(self.settle_s)
        frame = self.capture_frame()
        detections = list(self.detect(frame))

        if detections:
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
            self.idle_cycles = 0
            self.track(match)
            return

        # Item not in this frame — count the miss and maybe give up.
        self._lost_cycles += 1
        if self._lost_cycles >= self.track_lost_k:
            log.debug("tracked %r lost for %d cycles — back to sweep",
                      self._tracked_label, self._lost_cycles)
            self._exit_tracking()

    def _on_detection(self, detections: Sequence[Detection]) -> None:
        """Enter tracking mode on the best detection + reset backoff."""
        best = self._best(detections)
        self.announce(self._summary(detections))
        self.track(best)
        self.tracking = True
        self._tracked_label = best.label
        self._lost_cycles = 0
        self.idle_cycles = 0  # any detection resets the backoff schedule

    def _match_tracked(
        self, detections: Sequence[Detection]
    ) -> Optional[Detection]:
        """Best detection matching the tracked label, or None if absent."""
        candidates = [d for d in detections if d.label == self._tracked_label]
        if not candidates:
            return None
        return self._best(candidates)

    def _exit_tracking(self) -> None:
        """Leave tracking mode and resume sweeping."""
        self.tracking = False
        self._tracked_label = None
        self._lost_cycles = 0

    def _advance_position(self) -> None:
        """Move to the next sweep position, wrapping at the end."""
        self._pos_index = (self._pos_index + 1) % len(self.sweep_plan)

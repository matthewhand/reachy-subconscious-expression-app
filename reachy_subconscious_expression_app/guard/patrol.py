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
import math
import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Sequence

log = logging.getLogger("guard.patrol")


# ---- M103: burst-capture during a detection/alarm -------------------------
#
# A single idle patrol captures only ~1 frame per sweep position (≈1/min once
# the backoff has relaxed), so a real intruder event leaves only a handful of
# gallery frames — too thin a record. M103 fires a CAPTURE BURST on the SAME
# trigger as the M98 light alarm (the sweep->tracking lock-on in
# ``_on_detection``): a frame every ``REACHY_GUARD_BURST_INTERVAL_S`` for up to
# ``REACHY_GUARD_BURST_MAX_S``, each saved via the existing gallery capture path
# AND annotated with the triggering detection's labels so M100's
# detection-aware retention KEEPS them (an annotated frame HAS a detection).
#
# It is off the hot path: the controller hands a closure to a DAEMON thread
# (the injected ``start_burst_capture`` sink, mirroring M98's
# ``trigger_light_alarm``), which returns immediately so the alert announce,
# expression, M98 strobe and head-tracking are never blocked. The burst is
# debounced to ONCE per lock-on (``_on_detection`` runs only on the
# sweep->tracking transition, not every tracking frame), and bounded by both
# the interval and the max duration so it can never fill tmpfs.

# Seconds between burst captures (≈ the M98 strobe flip cadence so the gallery
# record tracks the alarm). Env-tunable; a bad/non-positive value falls back.
BURST_INTERVAL_S_DEFAULT: float = 1.5
# Hard cap on the burst's total duration. Aligned with the M98 light-alarm
# ``MAX_S_DEFAULT`` (30s): the burst documents the SAME intruder-event window
# the strobe runs for. The full lock-on/track window
# (``track_lost_timeout_s``, default 180s) would, at 1.5s/frame, write ~120
# frames into RAM-backed tmpfs per event — far more than needed to document the
# event and a tmpfs-pressure risk — so we take the tighter, alarm-aligned 30s
# bound (≈20 frames). The injected ``should_continue`` gate also ends the burst
# early if guard disengages mid-event. Env-tunable.
BURST_MAX_S_DEFAULT: float = 30.0


def burst_capture_enabled() -> bool:
    """Whether the M103 detection burst-capture is ON. DEFAULT ON.

    A security event should be richly documented, so this ships ENABLED (unlike
    the M98 alarm / M99 deep pass which ship dark). Read fresh from
    ``REACHY_GUARD_BURST_CAPTURE`` at call time (house pattern) so an operator
    can flip it live without a restart; only an explicit falsey value
    (``0``/``false``/``no``/``off``) turns it off, restoring the historical
    single-capture-per-lock-on behaviour byte-for-byte.
    """
    return os.environ.get(
        "REACHY_GUARD_BURST_CAPTURE", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _burst_interval_s() -> float:
    """Seconds between burst captures, read fresh from env; default on bad."""
    try:
        v = float(os.environ.get("REACHY_GUARD_BURST_INTERVAL_S",
                                 BURST_INTERVAL_S_DEFAULT))
        return v if v > 0 else BURST_INTERVAL_S_DEFAULT
    except (TypeError, ValueError):
        return BURST_INTERVAL_S_DEFAULT


def _burst_max_s() -> float:
    """Hard cap on the burst's total duration (seconds), read fresh from env."""
    try:
        v = float(os.environ.get("REACHY_GUARD_BURST_MAX_S", BURST_MAX_S_DEFAULT))
        return v if v > 0 else BURST_MAX_S_DEFAULT
    except (TypeError, ValueError):
        return BURST_MAX_S_DEFAULT


def run_burst_capture(
    capture_and_annotate: Callable[[Sequence["Detection"]], None],
    detections: Sequence["Detection"],
    *,
    should_continue: Optional[Callable[[], bool]] = None,
    clock: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    interval_s: Optional[float] = None,
    max_s: Optional[float] = None,
) -> int:
    """Capture a BURST of frames during a detection event (blocking body).

    Calls ``capture_and_annotate(detections)`` every ``interval_s`` for up to
    ``max_s`` (or until ``should_continue`` goes False), each call saving a
    frame via the existing gallery capture path AND annotating it with the
    triggering detection's labels so M100 retention keeps it. The first capture
    fires immediately (so even a sub-interval burst records >=1 frame), then one
    per interval until the cap.

    Blocking — the caller (the orchestrator's injected sink) runs it on a daemon
    thread so the patrol/alarm/track are never blocked. Fully injectable
    (capture closure, clock, sleeper, gate) so tests drive it with an injected
    clock and NO real sleeps/camera/gallery. Best-effort: a capture error is
    swallowed + logged so it can NEVER wedge the patrol or the alarm; returns
    the number of frames captured (for tests/telemetry).
    """
    cont = should_continue or (lambda: True)
    now = clock or time.monotonic
    nap = sleep or time.sleep
    interval = interval_s if interval_s is not None else _burst_interval_s()
    cap_s = max_s if max_s is not None else _burst_max_s()

    captured = 0
    start = now()
    while cont() and (now() - start) < cap_s:
        try:
            capture_and_annotate(detections)
            captured += 1
        except Exception:  # noqa: BLE001 — a capture error must never wedge anything
            log.debug("guard burst capture frame failed (non-fatal)",
                      exc_info=True)
        # Re-check the gate, and only pay the interval if the NEXT frame would
        # still land within the cap — so we exit promptly when guard disengages
        # mid-burst and never sleep a dangling final interval that captures
        # nothing (e.g. a tiny cap with a large interval must not stall the
        # daemon thread for a whole interval after its one frame).
        if not cont() or (now() - start) + interval >= cap_s:
            break
        nap(interval)
    log.debug("guard burst capture: %d frame(s) over <=%.1fs", captured, cap_s)
    return captured


def trigger_burst_capture(
    capture_and_annotate: Callable[[Sequence["Detection"]], None],
    detections: Sequence["Detection"],
    *,
    should_continue: Optional[Callable[[], bool]] = None,
    thread_name: str = "guard-burst-capture",
) -> Optional[threading.Thread]:
    """Fire the detection burst-capture on a DAEMON thread (the lock-on entry).

    Returns immediately so the patrol's alert announce, expression, M98 strobe
    and head-tracking are never blocked. Returns the spawned thread (tests can
    join it) or ``None`` when the M103 flag is off / the spawn failed — the
    patrol must continue regardless.

    The thread runs :func:`run_burst_capture`, which is itself failure-isolated;
    this wrapper additionally guards the thread spawn so even ``Thread.start()``
    raising (resource exhaustion) can't wedge the patrol.
    """
    if not burst_capture_enabled():
        return None
    try:
        t = threading.Thread(
            target=run_burst_capture,
            args=(capture_and_annotate, detections),
            kwargs={"should_continue": should_continue},
            name=thread_name,
            daemon=True,
        )
        t.start()
        return t
    except Exception:  # noqa: BLE001 — a failed spawn must not wedge the patrol
        log.warning("guard burst capture: thread spawn failed (non-fatal)",
                    exc_info=True)
        return None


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


def _spoken_from_verdict(verdict: Any) -> str:
    """Spoken line from a deep-pass verdict (Verdict, dict, or None)."""
    if verdict is None:
        return ""
    if isinstance(verdict, dict):
        spoken = str(
            verdict.get("spoken") or verdict.get("description") or ""
        ).strip()
        labels = verdict.get("labels") or []
    else:
        spoken = str(getattr(verdict, "description", "") or "").strip()
        labels = getattr(verdict, "labels", None) or []
    if spoken:
        return spoken
    try:
        from .vision_llm import compose_alert_line
        return compose_alert_line(list(labels))
    except Exception:
        return ""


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


# person / Haar face / body box are the same lock-on target (issue #40).
_PERSON_TRACK_LABELS = frozenset({"person", "face", "body", "human"})


def same_track_label(want, got) -> bool:
    """True when two detection labels are the same track identity."""
    a = str(want or "").strip().lower()
    b = str(got or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    return a in _PERSON_TRACK_LABELS and b in _PERSON_TRACK_LABELS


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
    # Hard cap on lock-on duration even while the target is STILL visible.
    # Without this, a person who stays in frame freezes the sweep forever
    # (operator report: "guard mode but not patrolling"). None = no max.
    track_max_s: Optional[float] = None
    # Inter-step sleep while tracking (re-capture / re-look cadence). Must be
    # short — using ``base_delay`` (often pan_interval 60s) made tracking look
    # completely frozen. Sweep mode still uses ``delay`` / backoff.
    track_poll_s: float = 2.0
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
    # M103 — detection burst-capture. Fired ONCE per lock-on (in _on_detection,
    # alongside the announce + emotion + M98 alarm), so it is naturally debounced
    # to one burst per detection — _on_detection runs only on the sweep->tracking
    # transition, NOT every tracking frame while the same person stays in view.
    # The sink is handed the triggering detections and launches the capture burst
    # on a daemon thread, returning immediately (the orchestrator wraps
    # guard.patrol.run_burst_capture); a failure must never wedge the patrol or
    # block the alert/expression/alarm/track. None (default + most unit tests) =
    # no burst, so the historical single-capture-per-lock-on behaviour is
    # byte-for-byte unchanged.
    start_burst_capture: Optional[Callable[[Sequence[Detection]], None]] = None
    # Optional once-per-lock-on side effect (e.g. antenna up/down flourish).
    # Called after announce/emotion/alarm/burst/track have been attempted.
    # None (default + unit tests) = no extra gesture.
    on_lock_on: Optional[Callable[[Sequence[Detection]], None]] = None
    # ---- operator controls (guard.settings) ------------------------------
    # When False, a person/animal lock-on tracks but does NOT speak an alert
    # phrase. Default True keeps the spoken lock-on announce.
    announce_on_detection: bool = True
    # Optional single override phrase for the lock-on announce. When set, used
    # instead of the ``alert_phrases`` pool (still supports {label}/{n}).
    alert_text: Optional[str] = None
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
    #   expensive LLM-vision pass: deep_pass(detections) -> verdict | None.
    #   The injected closure (guardian) sends the frame to the configured
    #   endpoint, writes consensus to the gallery, and MAY return a verdict
    #   (labels + spoken line) so the lock-on announce can mention a weapon
    #   or a group. None (default + unit tests) = NO deep pass. A failure
    #   is swallowed so a deep pass can NEVER wedge the patrol or disturb the
    #   M98 alarm / alert / expression in _on_detection.
    deep_pass: Optional[Callable[[Sequence[Detection]], Any]] = None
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
    # ---- M102 manual pan request (WebUI guard controls) ------------------
    # consume_pan_request — best-effort hook the patrol calls at the TOP of
    #   each sweep step: consume_pan_request() -> 'left'|'right'|'center'|None.
    #   A returned direction NUDGES the sweep target to its matching yaw
    #   extreme ('left'=max yaw, 'right'=min yaw) or centre ('center'=closest
    #   to 0.0); the patrol then pans there via its EXISTING pan/sweep path
    #   below and resumes normal sweeping from that position — it never
    #   bypasses the sweep or opens a second motor owner (the patrol is the
    #   sole motor owner, M1.7/M62). The hook reads + clears a file-backed
    #   contract (live_contracts.consume_pan_request) so a click fires once.
    #   None (default + most unit tests) = no manual-pan honouring, so the
    #   sweep is byte-for-byte unchanged. A failure here must NEVER wedge the
    #   sweep, so the call is wrapped + swallowed.
    consume_pan_request: Optional[Callable[[], Optional[str]]] = None
    # One-shot free-text look-at (POST /look_at while Guard owns motors).
    # consume_look_at_request() -> query str | None; on_look_at(query) runs
    # capture + locate + look_at_image on THIS patrol thread. None = ignore.
    consume_look_at_request: Optional[Callable[[], Optional[str]]] = None
    on_look_at: Optional[Callable[[str], None]] = None

    # ---- patrol on/off toggle (WebUI guard controls) ---------------------
    # patrol_enabled_get — best-effort hook the patrol calls each sweep step to
    #   learn whether AUTOMATIC panning is on. When it returns False the patrol
    #   HOLDS its current position: it skips the sweep pan + cursor advance, but
    #   STILL consumes manual pan requests and STILL captures/detects (so the
    #   operator can aim it by hand and lock-on still fires) — a stationary
    #   sentry. None (default + most unit tests) = always enabled, so the sweep
    #   is byte-for-byte unchanged. A failure here must NEVER wedge the sweep, so
    #   the call is wrapped + swallowed (treated as enabled = fail-safe-watching).
    patrol_enabled_get: Optional[Callable[[], bool]] = None

    # ---- head-pitch override (WebUI head-pitch slider) -------------------
    # head_pitch_get — best-effort hook returning an absolute head pitch in
    #   DEGREES (0 = level, + = up) or None for "no override". When set, the
    #   patrol passes the pitch (a float) as the head hint to pan_to on every
    #   pan, so the operator's held nod overrides the sweep's coarse up/down cue;
    #   None restores the sweep's own head hints. Applied wherever a pan already
    #   happens (manual pan or, when the patrol is panning, each sweep step) — a
    #   pitch set while the patrol is paused takes effect on the next pan/resume.
    #   None (default + most unit tests) = sweep controls the head, byte-for-byte
    #   unchanged. A failure is swallowed (treated as no override).
    head_pitch_get: Optional[Callable[[], Optional[float]]] = None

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
    # Wall-clock when the current lock-on began — drives ``track_max_s``.
    _track_started_t: float = field(default=0.0, init=False)
    # Rotation cursor for ``express_order == "sequential"``.
    _emotion_seq: int = field(default=0, init=False)
    # One-shot ABSOLUTE body-yaw override for a manual ANGLE pan request (WebUI
    # slider): set by _apply_pan_value on a numeric request and consumed by the
    # next _step_sweep, which pans there once (clamped to the sweep extent) then
    # resumes normal sweeping from the nearest position. None = no override.
    _manual_yaw: Optional[float] = field(default=None, init=False)
    # Last body yaw this controller commanded (sweep position or manual angle),
    # published so the WebUI slider can show the live position. None until the
    # first pan.
    _current_yaw: Optional[float] = field(default=None, init=False)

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

    def sleep_after_step(self) -> float:
        """Seconds the guardian should sleep after the last ``step()``.

        Tracking uses a short poll cadence; sweep uses the exponential
        ``delay`` backoff. Call this instead of ``delay`` alone so lock-on
        does not inherit a 60s pan_interval wait.
        """
        if self.tracking:
            try:
                return max(0.3, float(self.track_poll_s))
            except (TypeError, ValueError):
                return 2.0
        return float(self.delay)

    # ---- public API ------------------------------------------------------

    def step(self) -> None:
        """Run exactly one patrol cycle.

        In tracking mode this re-captures + re-detects and keeps tracking the
        item (or drops back to sweeping after `track_lost_k` misses). In sweep
        mode it pans to the next position, settles, captures and detects;
        detections enter tracking mode, otherwise the patrol advances and the
        backoff/idle counters tick.
        """
        if self._maybe_run_look_at():
            return
        if self.tracking:
            self._step_tracking()
        else:
            self._step_sweep()

    def _maybe_run_look_at(self) -> bool:
        """Consume one pending look-at query and run it on the patrol thread.

        Returns True if a look-at ran (caller should skip this sweep/track
        tick). Best-effort: a hook failure never wedges the patrol.
        """
        if self.consume_look_at_request is None or self.on_look_at is None:
            return False
        try:
            query = self.consume_look_at_request()
        except Exception:
            log.debug("consume_look_at_request raised; ignoring", exc_info=True)
            return False
        if not query:
            return False
        try:
            self.on_look_at(str(query))
        except Exception:
            log.debug("on_look_at raised; ignoring", exc_info=True)
        return True

    @property
    def current_position(self) -> LookPosition:
        """The sweep position step() will pan to next (sweep mode)."""
        return self.sweep_plan[self._pos_index]

    @property
    def tracked_label(self) -> Optional[str]:
        """The label of the currently locked-on target, or None when sweeping.

        Public, read-only view of the lock-on state for OUT-OF-PROCESS surfaces
        (the orchestrator publishes this into the guardian-state contract so the
        WebUI can show a "locked on: X" badge). Returns None whenever ``tracking``
        is False so a stale ``_tracked_label`` can never read as a live lock-on."""
        return self._tracked_label if self.tracking else None

    @property
    def current_yaw(self) -> Optional[float]:
        """The last body yaw this controller commanded (radians), or None.

        Published out-of-process so the WebUI angle slider can show the live
        position. None until the first pan."""
        return self._current_yaw

    @property
    def yaw_extent(self) -> float:
        """Half-range of the sweep (max |body_yaw| across the plan, radians).

        The WebUI slider uses ``[-yaw_extent, +yaw_extent]`` as its range and the
        patrol clamps any manual angle request to it, so the slider can never ask
        the base past where the sweep itself goes."""
        return max(abs(p[0]) for p in self.sweep_plan)

    # ---- internals -------------------------------------------------------

    def _best(self, detections: Sequence[Detection]) -> Detection:
        """Highest-confidence detection (ties resolved by first occurrence).

        ``confidence`` (NOT ``score``) to match ``guard.vision.Detection`` — see
        the Detection Protocol note. A wrong field name here raises on every real
        detection and silently suppresses all announcements.
        """
        return max(detections, key=lambda d: d.confidence)

    def _alert_text(
        self, detections: Sequence[Detection], *, verdict: Any = None,
    ) -> str:
        """Spoken lock-on line for this sighting.

        Prefers the vision deep-pass ``spoken`` line (or a composed line from
        its indoor-security labels: weapon / 2+ people). Falls back to the
        operator ``alert_text`` override, then a random phrase from
        ``alert_phrases`` with ``{label}`` / ``{n}`` filled in.
        """
        tailored = _spoken_from_verdict(verdict)
        if tailored:
            return tailored
        best = self._best(detections)
        if self.alert_text:
            phrases = [self.alert_text]
        else:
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

        M102 — before reading the sweep target, CONSUME any pending manual
        pan request (WebUI guard controls) and, if present, steer the sweep
        to the requested extreme/centre by repositioning the sweep cursor.
        The pan then happens via the SAME existing pan path below, so the
        request is honoured cooperatively (no direct goto, no second motor
        owner) and the patrol resumes normal sweeping from there. A manual ANGLE
        request (slider) instead sets a one-shot ``_manual_yaw`` override that we
        pan to here directly (clamped to the extent) before resuming the sweep.
        ``_current_yaw`` records what we commanded so the WebUI slider can show
        the live position.
        """
        self._maybe_apply_pan_request()
        patrol_on = self._patrol_enabled()
        pitch = self._head_pitch_override()  # degrees, or None for sweep-controlled
        if self._manual_yaw is not None:
            # One-shot absolute-angle pan (slider). Use the nearest position's
            # head hint; skip the centre-neutral re-square (an explicit angle is
            # a deliberate look-there, not a sweep crossing centre). A manual pan
            # is honoured EVEN WHEN the patrol is paused — the operator can still
            # aim a held sentry by hand. A held head-pitch overrides the hint.
            body_yaw = self._manual_yaw
            self._manual_yaw = None
            head_hint = self.sweep_plan[self._pos_index][1]
            self.pan_to(body_yaw, pitch if pitch is not None else head_hint,
                        self.settle_s)
            self._current_yaw = body_yaw
        elif patrol_on:
            body_yaw, head_hint = self.sweep_plan[self._pos_index]
            if (
                self.stand_up_straight
                and self.center_to_neutral is not None
                and abs(body_yaw) < 1e-9
                and pitch is None
            ):
                # A held head pitch wins over the centre-neutral re-square — the
                # operator asked for a specific nod, so don't square it away.
                self.center_to_neutral()
            else:
                self.pan_to(body_yaw, pitch if pitch is not None else head_hint,
                            self.settle_s)
            self._current_yaw = body_yaw
        # else: patrol paused with no manual request — HOLD position (no pan).
        # A head pitch set while paused applies on the next pan/resume.
        self.sleep(self.settle_s)
        frame = self.capture_frame()
        detections = list(self.detect(frame))

        if detections:
            # M99 — fire the deep pass FIRST (best-effort, budgeted), so the
            # gallery sidecar gets the detector+LLM consensus AND the spoken
            # line (weapon / 2+ people) is available for the lock-on announce.
            # A failure here never blocks the alert/emotion/alarm.
            verdict = self._maybe_deep_pass(detections)
            self._on_detection(detections, verdict=verdict)
            return

        # Nothing seen — idle bookkeeping, then advance the sweep (only when the
        # patrol is panning; a paused sentry holds its cursor where it is).
        self.idle_cycles += 1
        if self.idle_cycles % self.sigh_every == 0:
            self.play_primitive(self.idle_primitive)
        if patrol_on:
            self._advance_position()

    def _step_tracking(self) -> None:
        """One tracking cycle: re-capture, keep tracking the item if present.

        A pending MANUAL pan request takes precedence over the live target: the
        operator clicking a guard pan control during an active lock-on BREAKS the
        lock-on (``_maybe_interrupt_track_with_pan``) and hands the base back to
        the sweep, steered to the requested extreme/centre. Checked FIRST so the
        override is honoured before we spend a capture/detect on the old target."""
        if self._maybe_interrupt_track_with_pan():
            return
        # Max lock-on even while still visible — resume sweeping so guard does
        # not freeze on one person forever.
        if (
            self.track_max_s is not None
            and self.track_max_s > 0
            and (self.now() - self._track_started_t) >= self.track_max_s
        ):
            log.info(
                "tracked %r for %.0fs (max) — resume sweep",
                self._tracked_label, self.track_max_s,
            )
            self._exit_tracking()
            return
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

    def _on_detection(
        self, detections: Sequence[Detection], *, verdict: Any = None,
    ) -> None:
        """Lock on to the best detection: sound a random alert, express a
        random alert emotion, then enter head-tracking + reset backoff.

        Order matters: ANNOUNCE first (so the alert leads), then the emotion
        (a brief expressive burst this patrol thread plays directly — it is the
        sole motor driver in guard, so this is race-free), then start tracking.
        Sweeping stops the instant ``tracking`` is set (#3a: motors only track,
        no more panning) until the lost-timeout brings us back to patrol.
        """
        best = self._best(detections)
        # announce + track are best-effort like the sibling side-effects below:
        # a raise here MUST NOT skip the tracking-state transition, else the
        # once-per-lock-on debounce (which keys off ``tracking``) is defeated
        # and the next sweep step re-fires the whole alert/alarm/burst on the
        # same target. (track() also re-runs every _step_tracking, so a failed
        # initial track self-heals on the next step.)
        if self.announce_on_detection:
            try:
                self.announce(self._alert_text(detections, verdict=verdict))
            except Exception:  # noqa: BLE001
                log.warning("guard patrol: announce failed on lock-on (non-fatal)",
                            exc_info=True)
        self._play_alert_emotion()
        self._fire_light_alarm()
        self._start_burst_capture(detections)
        try:
            self.track(best)
        except Exception:  # noqa: BLE001
            log.warning("guard patrol: initial track failed on lock-on "
                        "(non-fatal; re-tracked next step)", exc_info=True)
        self.tracking = True
        self._tracked_label = best.label
        self._lost_cycles = 0
        self._last_match_t = self.now()  # start the lost-timeout clock
        self._track_started_t = self.now()  # start the max lock-on clock
        self.idle_cycles = 0  # any detection resets the backoff schedule
        if self.on_lock_on is not None:
            try:
                self.on_lock_on(detections)
            except Exception:  # noqa: BLE001
                log.debug("guard patrol: on_lock_on failed (non-fatal)",
                          exc_info=True)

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

    def _start_burst_capture(self, detections: Sequence[Detection]) -> None:
        """M103 — start a capture burst for this lock-on (best-effort).

        No-op unless a ``start_burst_capture`` sink is injected (None in unit
        tests + when the M103 flag is off, so existing behaviour is unchanged).
        Fired ONCE per lock-on (debounced to one burst per detection, like the
        M98 alarm above — ``_on_detection`` runs only on the sweep->tracking
        transition). The sink launches the burst on a daemon thread and returns
        immediately; any failure here is swallowed so the burst can NEVER wedge
        the patrol or block the alert / expression / alarm / head-track that
        already fired above and follows. The triggering ``detections`` are passed
        through so each burst frame is annotated with their labels (→ M100 keeps
        them) even if no fresh detection result is available per tick.
        """
        if self.start_burst_capture is None:
            return
        try:
            self.start_burst_capture(detections)
        except Exception:  # noqa: BLE001 — the burst must never wedge the patrol
            log.debug("guard burst capture trigger failed (non-fatal)",
                      exc_info=True)

    def _match_tracked(
        self, detections: Sequence[Detection]
    ) -> Optional[Detection]:
        """Best detection matching the tracked label, or None if absent."""
        candidates = [
            d for d in detections
            if same_track_label(self._tracked_label, getattr(d, "label", None))
        ]
        if not candidates:
            return None
        return self._best(candidates)

    def _exit_tracking(self, *, announce: bool = True) -> None:
        """Leave tracking mode and resume sweeping (announcing the return if a
        ``track_return_announce`` line is configured).

        ``announce=False`` suppresses the "all clear, returning to patrol" line —
        used when the operator MANUALLY breaks the lock-on with a pan request
        (``_maybe_interrupt_track_with_pan``), where the return is deliberate, not
        a target that wandered off, so the canned all-clear would be misleading."""
        if announce and self.track_return_announce:
            try:
                self.announce(self.track_return_announce)
            except Exception:  # noqa: BLE001 — an announce hiccup must not wedge the patrol
                log.debug("track-return announce failed (non-fatal)", exc_info=True)
        self.tracking = False
        self._tracked_label = None
        self._lost_cycles = 0

    def _maybe_deep_pass(self, detections: Sequence[Detection]) -> Any:
        """M99 — run the deep pass on a detector hit, budgeted + best-effort.

        No-op unless a ``deep_pass`` hook is injected AND the per-sweep budget
        (``deep_pass_per_sweep``) has room AND the hit is deep-pass-worthy (a
        'quiet'-only frame defers). The count is per sweep pass and resets when
        the sweep wraps (see :meth:`_advance_position`). Any failure is
        swallowed — the deep pass must NEVER wedge the patrol or disturb the
        alert/expression/alarm that follows in ``_on_detection``."""
        if self.deep_pass is None or self.deep_pass_per_sweep <= 0:
            return None
        if self._deep_pass_count >= self.deep_pass_per_sweep:
            return None
        worthy = self.is_deep_pass_worthy
        if worthy is not None:
            try:
                if not worthy(detections):
                    return None  # quiet-only (e.g. a parked car) — defer
            except Exception:  # noqa: BLE001 — a broken predicate must not wedge the patrol
                log.debug("guard deep-pass worthiness check failed (non-fatal)",
                          exc_info=True)
                return None
        self._deep_pass_count += 1
        try:
            return self.deep_pass(detections)
        except Exception:  # noqa: BLE001 — the deep pass must never wedge the patrol
            log.debug("guard deep pass failed (non-fatal)", exc_info=True)
            return None

    def _pan_target_index(self, direction: str) -> Optional[int]:
        """Sweep-plan index for a manual pan ``direction``, or None.

        ``left`` -> the position with the MAX body_yaw (the sweep's left
        extreme), ``right`` -> the MIN body_yaw (right extreme), ``center``
        -> the position whose body_yaw is closest to 0.0. Works for any
        sweep_plan (including custom ones without an exact 0.0 entry); an
        unknown direction returns None so the request is ignored."""
        yaws = [p[0] for p in self.sweep_plan]
        if direction == "left":
            return max(range(len(yaws)), key=lambda i: yaws[i])
        if direction == "right":
            return min(range(len(yaws)), key=lambda i: yaws[i])
        if direction == "center":
            return min(range(len(yaws)), key=lambda i: abs(yaws[i]))
        return None

    def _patrol_enabled(self) -> bool:
        """Whether AUTOMATIC panning is on this step (default True).

        Reads the injected ``patrol_enabled_get`` hook (the WebUI patrol toggle).
        With no hook (default + most unit tests) the patrol always pans, so the
        sweep is byte-for-byte unchanged. A hook failure is swallowed and treated
        as enabled — a broken toggle must fail SAFE (keep watching), never
        silently freeze the patrol."""
        if self.patrol_enabled_get is None:
            return True
        try:
            return bool(self.patrol_enabled_get())
        except Exception:  # noqa: BLE001 — a bad toggle must not wedge the sweep
            log.debug("patrol_enabled_get raised; treating as enabled",
                      exc_info=True)
            return True

    def _head_pitch_override(self) -> Optional[float]:
        """The held head-pitch override in degrees, or None for sweep-controlled.

        Reads the injected ``head_pitch_get`` hook (the WebUI head-pitch slider).
        With no hook (default + most unit tests) returns None so the sweep's own
        head hints drive the head, byte-for-byte unchanged. A hook failure or a
        non-finite value is swallowed and treated as None — a broken slider must
        never drive the head to a wild pitch."""
        if self.head_pitch_get is None:
            return None
        try:
            val = self.head_pitch_get()
        except Exception:  # noqa: BLE001 — a bad hook must not wedge the sweep
            log.debug("head_pitch_get raised; treating as no override",
                      exc_info=True)
            return None
        if val is None:
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) else None

    def _maybe_apply_pan_request(self) -> None:
        """M102 — consume + apply one pending manual pan request, if any.

        Best-effort: with no ``consume_pan_request`` hook (the default) this
        is a no-op. Otherwise it reads + clears the contract; a recognised
        direction repositions the sweep cursor to the matching extreme/centre.
        This is the SWEEP-mode consumer; the tracking-mode mirror that breaks an
        active lock-on on a pan is :meth:`_maybe_interrupt_track_with_pan`. A pan
        that arrives mid-lock-on is consumed by THAT path (it interrupts the
        track); one that arrives while sweeping is consumed here. The whole thing
        is wrapped — a hook/contract failure must never wedge the sweep step, so it
        falls through to a normal sweep on error. A request may be a direction
        (left/right/center) or an absolute yaw ANGLE (WebUI slider); both are
        applied via :meth:`_apply_pan_value`."""
        if self.consume_pan_request is None:
            return
        try:
            req = self.consume_pan_request()
        except Exception:  # noqa: BLE001 — a bad contract must not wedge the sweep
            log.debug("consume_pan_request raised; ignoring", exc_info=True)
            return
        if req is None:  # NB: not ``not req`` — a 0.0 yaw (centre) is valid
            return
        self._apply_pan_value(req)

    def _maybe_interrupt_track_with_pan(self) -> bool:
        """Consume a pending manual pan request DURING a lock-on and break it.

        The mirror of :meth:`_maybe_apply_pan_request` for tracking mode: a
        recognised pan request (direction OR angle) makes the operator's intent
        win over the live target — we exit tracking (silently; this is a
        deliberate hand-back, not an all-clear) and point the sweep at the
        requested position, returning True so ``_step_tracking`` resumes sweeping
        from there on the next step. A no-op (returns False) without a
        ``consume_pan_request`` hook, with no pending request, or for an
        unrecognised direction — so the lock-on is left untouched and tracking
        continues. Best-effort: a hook/contract failure is swallowed and treated
        as "no request" so it can never wedge the track step. The single contract
        read here also means a pan request is consumed by EXACTLY one of the
        sweep/track paths per step, never both."""
        if self.consume_pan_request is None:
            return False
        try:
            req = self.consume_pan_request()
        except Exception:  # noqa: BLE001 — a bad contract must not wedge the track step
            log.debug("consume_pan_request raised during track; ignoring",
                      exc_info=True)
            return False
        if req is None:  # NB: not ``not req`` — a 0.0 yaw (centre) is valid
            return False
        if not self._apply_pan_value(req):
            return False  # unrecognised -> leave the lock-on untouched
        log.info("guard manual pan during lock-on: breaking track on %r",
                 self._tracked_label)
        self._exit_tracking(announce=False)
        # Pan NOW — do not wait for the next sweep cycle / pan_interval sleep.
        self._pan_once_to_applied_request()
        return True

    def _pan_once_to_applied_request(self) -> None:
        """Execute one pan to the pending manual yaw or cursor (post-request).

        Used when a manual pan interrupts lock-on so the body moves on the same
        step the request is consumed, not after a long idle wait.
        """
        pitch = self._head_pitch_override()
        if self._manual_yaw is not None:
            body_yaw = self._manual_yaw
            self._manual_yaw = None
            head_hint = self.sweep_plan[self._pos_index][1]
            self.pan_to(body_yaw, pitch if pitch is not None else head_hint,
                        self.settle_s)
            self._current_yaw = body_yaw
            return
        body_yaw, head_hint = self.sweep_plan[self._pos_index]
        self.pan_to(body_yaw, pitch if pitch is not None else head_hint,
                    self.settle_s)
        self._current_yaw = body_yaw

    def _nearest_index(self, yaw: float) -> int:
        """Sweep-plan index whose body_yaw is closest to ``yaw``."""
        return min(range(len(self.sweep_plan)),
                   key=lambda i: abs(self.sweep_plan[i][0] - yaw))

    def _apply_pan_value(self, value: "str | float") -> bool:
        """Apply a consumed manual pan request; return True iff recognised.

        A direction string (left/right/center) repositions the sweep cursor to
        the matching extreme/centre exactly as before. A numeric value is an
        ABSOLUTE body-yaw angle (radians, WebUI slider): it is CLAMPED to the
        sweep extent and stored as a one-shot ``_manual_yaw`` override that the
        next sweep step pans to (and the cursor snapped to the nearest position
        so the sweep resumes sensibly). An unknown direction returns False and
        changes nothing. A numeric request always applies (it is clamped, never
        rejected), so the slider can never ask the base past the sweep extent."""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            extent = self.yaw_extent
            yaw = max(-extent, min(extent, float(value)))
            self._manual_yaw = yaw
            self._pos_index = self._nearest_index(yaw)
            log.info("guard manual pan: angle=%.3f rad (req %.3f) -> nearest "
                     "sweep index %d", yaw, float(value), self._pos_index)
            return True
        idx = self._pan_target_index(value)
        if idx is None:
            return False
        # Direction left/right/center: snap cursor AND set a one-shot manual yaw
        # so the pan always runs on this step — even when auto-sweep is paused
        # (``patrol_enabled`` OFF only skips automatic advance, not operator pans).
        self._pos_index = idx
        self._manual_yaw = float(self.sweep_plan[idx][0])
        log.info("guard manual pan: %s -> sweep index %d (yaw=%.3f)",
                 value, idx, self.sweep_plan[idx][0])
        return True

    def _advance_position(self) -> None:
        """Move to the next sweep position, wrapping at the end.

        M99 — the per-sweep deep-pass budget resets when the sweep WRAPS back to
        its first position, so each fresh pass gets a clean budget."""
        self._pos_index = (self._pos_index + 1) % len(self.sweep_plan)
        if self._pos_index == 0:
            self._deep_pass_count = 0

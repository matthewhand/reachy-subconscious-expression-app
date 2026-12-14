"""Guardian orchestrator — sleep/wake state machine + thread lifecycle.

S3 split: module-level helpers extracted to sub-modules. All names remain
re-exported from here so ``from .orchestrator import X`` paths are unchanged.

  guardian/wake_models.py  — wake-word resolution, M19 person-detect, greetings
  guardian/guard_config.py — patrol config readers + heal constants
  guardian/conscious_hook.py — ConsciousHook / SystemdConsciousHook
"""

from __future__ import annotations

import logging
import json
import os  # noqa: F401
import subprocess  # noqa: F401
import threading
import time
import weakref
from typing import Any, Callable

from ..behaviours import idle_mode  # noqa: F401
from .active_controller import ActiveModeActions, ActiveModeController
from .idle_controller import IdleActions, IdleController  # noqa: F401
from .wave_controller import INELIGIBLE, WaveActions, WaveToChatController  # noqa: F401
from .wake_router import (
    ROUTE_GUARD,
    ROUTE_HA_ASSIST,
    ROUTE_HELP,
    ROUTE_IDLE,
    WakeRouter,
)
from ..core import live_contracts, mode_history
from ..core.capabilities import (
    GUARD_WAKE_MODEL,
    HELP_WAKE_MODEL,
    build_capability_announcement,
)
from ..conscious.conv_activity import conversation_activity_age_s
from ..identity.personas import (
    current_persona,
    on_persona_changed,
    persona_for_wake,
    set_current_persona,
)
from ..core.queue import DesiresQueue
from ..core.schema import MotionDesire
from ..subconscious.service import SubconsciousService
from ..subconscious.state_machine import State, StateMachine
from ..tts import wake_cache as _wake_cache  # noqa: F401
from ..audio.volume import VolumeController
from ..audio.sleep_amp import SleepAmp
from ..behaviours import (  # noqa: F401
    antenna_indicator,
    estop_latch,
    sleep_lock,
    timed_sleep,
)
from ..core import daemon_motors  # noqa: F401
from ..wakewords import armed_set as wake_armed_set
from ..wakewords import gating as wake_gating
from ..wakewords.listener import WakeWordListener
from . import noise_wake as _noise_wake
from . import voice_release as _voice_release  # noqa: F401
from ..wakewords.registry import DEFAULT_WAKE

# How the robot last left SLEEPING. Exposed on /state as guardian.wake_origin.
WAKE_ORIGIN_NOISE = "noise"
WAKE_ORIGIN_WAKE_WORD = "wake_word"
WAKE_ORIGIN_WAVE = "wave"
WAKE_ORIGIN_WEB_UI = "web_ui"
WAKE_ORIGIN_SCHEDULE = "schedule"
WAKE_ORIGIN_BOOT = "boot"
DEFAULT_NOISE_WAKE_RETURN_S = 45.0
DEFAULT_NOISE_PERSON_AGGRESSIVE_S = 60.0

_ENGAGE_KINDS = frozenset({
    "chat", "chat_turn", "transcript", "wake_word", "wakeword", "web_ui",
})


def classify_wake_origin(reason: str, *, deliberate: bool = False) -> str:
    """Map a leave-SLEEPING reason to a stable origin label."""
    r = (reason or "").strip().lower()
    if r.startswith("noise") or ":noise" in r:
        return WAKE_ORIGIN_NOISE
    if "wakeword" in r or r.startswith("voice-release"):
        return WAKE_ORIGIN_WAKE_WORD
    if r == "wave" or r.startswith("wave:") or r.endswith(":wave"):
        return WAKE_ORIGIN_WAVE
    if "schedule" in r:
        return WAKE_ORIGIN_SCHEDULE
    if r == "boot" or r.startswith("boot:"):
        return WAKE_ORIGIN_BOOT
    if deliberate or r.startswith("request:") or r.startswith("webui") or r in (
        "manual", "ha", "homeassistant", "web",
    ):
        return WAKE_ORIGIN_WEB_UI
    return WAKE_ORIGIN_WAKE_WORD


def note_user_engagement(kind: str = "chat") -> None:
    """Best-effort: a real chat turn / wake word resets the return-to-sleep clock."""
    g = live_guardian()
    if g is None:
        return
    try:
        g.note_engagement(kind)
    except Exception:
        log.debug("note_user_engagement failed", exc_info=True)


# S3 — re-exports from sub-modules (all public + private names tests reference)
from .conscious_hook import ConsciousHook, SystemdConsciousHook  # noqa: F401
from .guard_config import (  # noqa: F401
    ACTIVITY_FILE,
    DEFAULT_T_IDLE_SLEEP_S,
    DEFAULT_T_SHUTDOWN_S,
    GUARD_BASE_DELAY_S_DEFAULT,
    GUARD_BLACK_MEAN,
    GUARD_BLACK_RUN,
    GUARD_ENTER_MOTOR_WAIT_S_DEFAULT,
    GUARD_HEAL_COOLDOWN_S,
    GUARD_LABEL_BLACKLIST_DEFAULT,
    GUARD_SETTLE_S_DEFAULT,
    GUARD_STREAM_PERIOD_S,
    SUBCONSCIOUS_SUPERVISE_INTERVAL_S,
    WAKE_DISARM_CONV_GRACE_S,
    _GUARD_IDLE_VISION_EVERY,
    _PAN_ANGLE_MAX_RAD,
    _guard_base_calibrate_enabled,
    _guard_black_heal_decision,
    _guard_body_yaw_inverted,
    _guard_cadence,
    _guard_enter_motor_wait_s,
    _guard_idle_vision_every,
    _guard_label_blacklist,
)
from .wake_models import (  # noqa: F401
    DEFAULT_WAKE_MODELS,
    WAKE_GREETINGS,
    WAKE_PERSON_GREETINGS,
    WAKE_PERSON_GREETING_BUDGET_S_DEFAULT,
    WAKE_PERSON_GREETING_MAX_AGE_S_DEFAULT,
    _GREETING_CURSOR,
    _PERSON_GREETING_CURSOR,
    _PERSON_LABELS,
    _det_to_dict,
    _detections_have_person,
    _next_person_greeting,
    _next_wake_greeting,
    _read_recent_camera_frame,
    _wake_person_budget_s,
    _wake_person_greeting_enabled,
    _wake_person_max_age_s,
    resolve_wake_models,
)

log = logging.getLogger("guardian")
_camera_frame_lock = threading.Lock()


# ---- pure helpers for active-mode person yaw + face pitch (TDD-exercised) ----
# These compute offsets from Detection-like objects and delta values.
# "Face pitch" = head pitch (forward/backward nod/tilt) to keep the face centered vertically
# in the camera frame (changes camera elevation angle). Not roll (sideways).
# Separated so unit tests can drive them directly with plain objects (no camera/reachy).

def _compute_person_offsets(dets: list, frame_w: int, frame_h: int) -> tuple[float | None, float | None]:
    """Return (horiz_offset, vert_offset) or (None, None).
    horiz: -1 left ... +1 right from best person-like bbox.
    vert: -1 top ... +1 bottom, preferring explicit label=="face" .
    Uses duck-typed .label / .bbox .
    """
    if not dets:
        return None, None
    try:
        person_like = [d for d in dets if getattr(d, "label", "").lower() in ("person", "face", "body")] or list(dets)
        h = None
        if person_like:
            best = max(person_like, key=lambda d: (getattr(d, "bbox", (0,0,0,0))[2] or 0) * (getattr(d, "bbox", (0,0,0,0))[3] or 0))
            x, y, bw, bh = getattr(best, "bbox", (0, 0, 1, 1))
            fw = max(1, frame_w or 640)
            cx = x + bw / 2.0
            h = (cx - fw / 2.0) / (fw / 2.0)

        v = None
        faces = [d for d in dets if getattr(d, "label", "").lower() == "face"]
        if faces:
            bestf = max(faces, key=lambda d: (getattr(d, "bbox", (0,0,0,0))[2] or 0) * (getattr(d, "bbox", (0,0,0,0))[3] or 0))
            fx, fy, fbw, fbh = getattr(bestf, "bbox", (0, 0, 1, 1))
            fh = max(1, frame_h or 480)
            cy = fy + fbh / 2.0
            v = (cy - fh / 2.0) / (fh / 2.0)
        elif person_like and h is not None:
            # fallback vertical from the horiz best
            x, y, bw, bh = getattr(best, "bbox", (0, 0, 1, 1))  # type: ignore
            fh = max(1, frame_h or 480)
            cy = y + bh / 2.0
            v = (cy - fh / 2.0) / (fh / 2.0)
        return h, v
    except Exception:
        return None, None


def _yaw_delta(horiz_offset: float | None) -> float:
    """Proportional yaw delta (radians) with deadband.
    Per panorama/body_yaw convention (positive yaw = left), a person on the right
    (positive horiz_offset) requires negative yaw delta to turn the torso toward them.
    """
    if horiz_offset is None:
        return 0.0
    if abs(horiz_offset) < 0.02:
        return 0.0
    gain = 0.22
    max_d = 0.16
    # invert: +horiz (right) -> -yaw (turn right)
    return max(-max_d, min(max_d, -horiz_offset * gain))


def _pitch_delta(vert_offset: float | None) -> float:
    """Proportional head pitch delta (degrees, forward/backward tilt/nod).
    Negative vert (face high in frame) -> positive pitch (tilt head back to look up).
    This adjusts the camera's vertical aim to center the face. (Not head roll/side tilt.)"""
    if vert_offset is None:
        return 0.0
    if abs(vert_offset) < 0.02:
        return 0.0
    gain = 7.0
    max_d = 3.5
    # sign: vert<0 -> pitch >0 (matches "up" positive in guard helpers)
    return max(-max_d, min(max_d, -vert_offset * gain))


def _filter_alert_detections(dets, blacklist: frozenset | None = None) -> list:
    """Drop announce/lock-on labels. Face is never dropped (issue #43)."""
    skip = frozenset(
        s for s in (blacklist if blacklist is not None else _guard_label_blacklist())
        if s != "face")
    if not skip:
        return list(dets)
    return [d for d in dets
            if getattr(d, "label", "").lower() not in skip]


def _annotate_then_filter_detections(
    dets, *, gallery, eid: str | None, blacklist: frozenset | None = None,
) -> list:
    """Write every detection to the gallery sidecar, then filter for alert/track."""
    if gallery is not None and eid:
        if dets:
            gallery.annotate(eid, [_det_to_dict(d) for d in dets])
        else:
            gallery.mark_analyzed(eid)
    return _filter_alert_detections(dets, blacklist)


# M86 — module-level singleton TieredDetector for the guard patrol. Lazily
# constructed on first use (the import pulls in cv2 + builds the Haar cascades),
# so importing the orchestrator stays cheap and offline. The first real
# deep_scan will trigger the yolov8n.pt download on the Pi; the patrol cadence
# is slow by design so this is paid at most once. Pure perception — owns no
# robot connection. A construction failure logs + returns a no-op detector so
# the patrol degrades to "sees nothing" rather than crashing.
_guard_detector = None
_guard_detector_lock = threading.Lock()


class _NullDetector:
    """Fallback detector when TieredDetector can't be built (no cv2 / error)."""

    def detect(self, frame, *, deep_scan: bool = False):  # noqa: D401
        return []


def _get_guard_detector():
    """Return the shared TieredDetector, building it once on first call."""
    global _guard_detector
    if _guard_detector is not None:
        return _guard_detector
    try:
        from ..core.feature_budget import VISION, can_load
        if not can_load(VISION):
            return _NullDetector()
    except Exception:
        pass
    with _guard_detector_lock:
        if _guard_detector is None:
            try:
                from ..core.feature_budget import VISION, can_load
                if not can_load(VISION):
                    return _NullDetector()
            except Exception:
                pass
            try:
                from ..guard.vision import TieredDetector
                _guard_detector = TieredDetector()
            except Exception:
                log.exception("guard detector build failed; using null detector")
                _guard_detector = _NullDetector()
    return _guard_detector


def _release_guard_detector() -> None:
    """Drop the patrol detector so Sleep can load wake-word models."""
    global _guard_detector
    with _guard_detector_lock:
        det = _guard_detector
        _guard_detector = None
    if det is None:
        return
    rel = getattr(det, "release_yolo", None)
    if callable(rel):
        try:
            rel()
        except Exception:
            log.debug("release guard detector YOLO failed (non-fatal)",
                      exc_info=True)
    try:
        import gc
        gc.collect()
    except Exception:
        pass
    log.info("guard detector released (wakeword budget)")


# M99 — module-level singleton VisionLLMClient for the guard deep pass. The
# client is cheap to build and stateless (config is resolved LIVE per call), so
# one shared instance is fine. DEFAULT UNCONFIGURED — is_configured() is False
# until the operator sets VISION_LLM_* + flips the enable toggle, so this is
# inert (the patrol stays detector-only) until then.
_guard_vision_llm = None
_guard_vision_llm_lock = threading.Lock()


def _get_guard_vision_llm():
    """Return the shared VisionLLMClient, building it once on first call.

    A build failure (should be impossible — pure-python ctor) degrades to None,
    which the deep-pass closure treats as "no deep pass"."""
    global _guard_vision_llm
    if _guard_vision_llm is not None:
        return _guard_vision_llm
    with _guard_vision_llm_lock:
        if _guard_vision_llm is None:
            try:
                from ..guard.vision_llm import VisionLLMClient
                _guard_vision_llm = VisionLLMClient()
            except Exception:
                log.exception("guard vision-llm client build failed; deep pass disabled")
                _guard_vision_llm = None
    return _guard_vision_llm


def _guardian_asleep(g) -> bool:
    """True iff the guardian ``g`` is in SLEEPING. Tolerates partial
    guardians (tests bind single methods onto a bare namespace)."""
    st = getattr(g, "state", None)
    return st is not None and getattr(st, "current", None) == State.SLEEPING


# Issue #103 — Camera pane reads in-process stage-1 counters when the
# WebUI shares this process with the guardian. Separate-process readers
# use the wave-stats file published from the same snapshot.
_LIVE_GUARDIAN: weakref.ReferenceType[Any] | None = None


def live_guardian():
    """The Guardian this process last registered, or None."""
    ref = _LIVE_GUARDIAN
    return ref() if ref is not None else None


def _register_live(g) -> None:
    global _LIVE_GUARDIAN
    _LIVE_GUARDIAN = weakref.ref(g)


def _unregister_live(g) -> None:
    global _LIVE_GUARDIAN
    if live_guardian() is g:
        _LIVE_GUARDIAN = None


from .guard_patrol import _GuardPatrolMixin
from .sleep_noise import _SleepNoiseMixin
from .subconscious_supervisor import _SubconsciousSupervisorMixin
from .verb_look_at import _VerbLookAtMixin
from .wave_tracking import _WaveTrackingMixin


class Guardian(
    _SubconsciousSupervisorMixin,
    _GuardPatrolMixin,
    _WaveTrackingMixin,
    _VerbLookAtMixin,
    _SleepNoiseMixin,
):
    """Lifecycle orchestrator. Lives as long as the app runs."""

    _wake_origin: str | None = None
    _wake_return_upgraded: bool = False
    _last_person_seen_mono: float | None = None
    _vision_watch_start: float | None = None
    _vision_tick_mono: float | None = None
    _vision_ok: bool = False
    _vision_error_logged: bool = False
    VISION_STALE_S = 20.0

    def __init__(
        self,
        state: StateMachine | None = None,
        queue: DesiresQueue | None = None,
        conscious: ConsciousHook | None = None,
        wake_model: str | list[str] | None = None,
        t_idle_sleep_s: float = DEFAULT_T_IDLE_SLEEP_S,
        reachy: object | None = None,
        manage_wake_for_conversation: bool = False,
        volume: VolumeController | None = None,
        amp: SleepAmp | None = None,
    ) -> None:
        self.state = state or StateMachine(initial=State.IDLE)
        self.queue = queue or DesiresQueue()
        self.conscious = conscious or ConsciousHook()
        # M62 — folded-app only: drive the wake-word arm state off the
        # conversation-activity heartbeat (see _reconcile_wake_arm_for_conv).
        # Off by default so the standalone guardian (systemd-managed conv, which
        # never stamps the heartbeat) keeps its historical wake()/sleep()-driven
        # arm/disarm untouched. The folded app shell flips this on.
        self._manage_wake_for_conv = manage_wake_for_conversation
        # M62 — shared ReachyMini handle. When the folded app shell owns the
        # single connection it passes the handle here; _spawn_subconscious then
        # injects it so the subconscious shares the one motor owner / audio
        # device instead of opening its own under the file motor_lock. None
        # (standalone guardian) keeps the historical self-owned behaviour.
        self._reachy = reachy
        # wake_model: None → env-driven default pair; str → single model
        # (back-compat); list → multi-model. resolve_wake_models() handles
        # CSV parsing + validation when we read from env.
        if wake_model is None:
            self.wake_models: list[str] = resolve_wake_models()
        elif isinstance(wake_model, str):
            self.wake_models = [wake_model]
        else:
            self.wake_models = list(wake_model)
        # M67 — an EXPLICIT ctor wake_model pins the set: the file-backed
        # armed-set poll must not override a caller that asked for specific
        # models (tests, special deployments). The config-driven default
        # (wake_model=None — every live entrypoint) stays live-reloadable.
        self._wake_models_pinned = wake_model is not None
        # M67 — change-detection token for the armed-set file ((mtime_ns,
        # size) or None); baselined when the listener starts so a pre-boot
        # file doesn't trigger a spurious re-arm on the first tick.
        self._wake_armed_sig: object | None = None
        # M67 — injectable listener factory so re-arm tests swap in a fake
        # without monkeypatching the module symbol.
        self._listener_factory = WakeWordListener
        # Back-compat: expose the first model as .wake_model so existing
        # callers that read it (e.g. log scrapers) keep working.
        self.wake_model = self.wake_models[0]
        self.t_idle_sleep_s = t_idle_sleep_s
        # Issue #62/#63 — sleep-entry clock (noise-wake grace), the noise-to-
        # Statue policy, and the single-flight voice-release window flag.
        self._sleep_since_mono = time.monotonic()
        self._noise_policy = _noise_wake.NoiseWakePolicy()
        self._noise_busy = threading.Event()
        self._release_busy = threading.Event()

        # Idle mode (behaviours/idle_mode): an awake-but-unengaged state the
        # inactivity timer enters once the robot idles past t_idle_sleep_s. While
        # in it the robot plays a calm "still alive" animation every
        # ``animate_every_s`` and, after ``sleep_after_s`` of continuous idling,
        # escalates to a real lifecycle sleep. The state + per-tick sequencing
        # live in the IdleController collaborator (the first slice of decomposing
        # this god-object); ``_idle_since`` / ``_idle_last_anim`` below stay as
        # thin properties onto it so existing call sites + tests are unchanged.
        self._idle = IdleController()

        # Active mode (behaviours/active_mode, DEFAULT OFF): self-initiate a
        # conversation on an upward ambient-noise band breach (no wake word), then
        # exit if the webcam sees no person within the grace window. State +
        # sequencing live in the ActiveModeController collaborator; the
        # _active_mode_loop feeds it noise + presence ticks. _active_last_presence
        # paces the (expensive) person-detection while engaged.
        self._active = ActiveModeController()
        self._active_last_presence: float = 0.0
        self._active_had_prelim: bool = False  # for two-stage prelim shock in active
        self._active_target_yaw: float = 0.0   # maintained torso yaw estimate for person centering in active mode
        self._active_target_pitch: float = 0.0 # head pitch (forward/back tilt deg) to keep face vertically centered (camera elevation) in active mode

        # Wave-to-chat (issue #48, behaviours/wave_to_chat, default ON): while
        # awake-but-idle, a light pose pass on the camera watches for a person
        # waving; a wave plays a wave-back greeting and starts chat. Sequencing
        # (detector + toggle + cooldown) lives in WaveToChatController; the
        # _wave_loop feeds it. ``_wave_pose`` is injectable for tests (None ->
        # the shared yolov8n-pose estimator, loaded lazily).
        self._wave = WaveToChatController()
        self._wave_pose = None
        self._wave_person_seen = False
        self._wave_person_seen_ts = 0.0
        self._wave_grey = None
        self._wave_last_pose_ts = 0.0
        self._wave_mode_event = threading.Event()
        self._wave_motion = None
        self._statue_camera_ts = 0.0

        # Chat tracking (issue #50): during a chat the same pose loop aims the
        # body (large offsets) + head (fine) at the person. Pure controller in
        # behaviours/chat_tracking; paused while a gesture owns the motors.
        from ..behaviours.chat_tracking import ChatTracker
        from ..expression.anim_handoff import AnimHandoff
        self._tracker = ChatTracker()
        self._track_hold_until = 0.0
        self._wave_last_sample = (None, 0, 0)   # (keypoints, w, h) of last wave frame
        self._anim_handoff = AnimHandoff()

        # Statue (issue #48 amendment): the waiting posture. Motors up and
        # still, no chat, camera wave detector running AND the wake-word
        # armed. A wave or a wake-word leaves Statue (greet + chat); when
        # the chat ends the guardian goes back to Statue. The return-to-sleep
        # timer still applies (noise origin is short; wake-word / Wake is
        # the idle window). ``_statue`` = in Statue right now;
        # ``_wait_in_statue`` = Statue is the home posture to return to
        # (boot mode 'statue' or the WebUI Statue pad). Cleared by Sleep /
        # Guard / e-stop (``_statue``) and by an explicit body-only wake (both).
        self._statue = False
        self._wait_in_statue = False
        self._statue_left_ts = 0.0
        # Last leave-SLEEPING cause. Noise stays noise across a following
        # wave; a real chat turn or wake word upgrades the timer only.
        self._wake_origin: str | None = None
        self._wake_return_upgraded = False
        # Face/person last seen (wave-sampling + chat tracking). None until a
        # successful vision tick; a camera/estimator error leaves these alone
        # and does not count as "nobody there".
        self._last_person_seen_mono: float | None = None
        self._vision_watch_start: float | None = None
        self._vision_ok: bool = False
        self._vision_error_logged: bool = False
        # Chat volume (issue #48 / #53): every chat entry forces the speaker to
        # 100%; the pre-chat level is restored when the chat ends. Generation
        # token invalidates orphan re-assert threads from a prior chat.
        self._pre_chat_volume: int | None = None
        self._chat_volume_gen: int = 0

        # Wake-word routing: the pure model_name -> route decision (M64
        # precedence: action words first, then the mode map) lives in the
        # WakeRouter collaborator; _on_wake_event does the per-wake housekeeping
        # then dispatches to the matching handler on this object.
        self._wake_router = WakeRouter(
            help_model=HELP_WAKE_MODEL, guard_model=GUARD_WAKE_MODEL)

        self._stop = threading.Event()
        self._subconscious: SubconsciousService | None = None
        self._subconscious_thread: threading.Thread | None = None
        self._listener: WakeWordListener | None = None
        self._watchdog_thread: threading.Thread | None = None

        # M73 — lifecycle lock (HIGH race fix from the 2026-05-29 audit).
        # wake()/sleep()/_spawn_subconscious()/_stop_subconscious() are reached
        # from THREE threads concurrently: the wake-word listener
        # (_on_wake_event), the inactivity timer (_inactivity_loop -> sleep), and
        # the request poll loop (_handle_request_verb -> sleep/wake). Without a
        # lock, an inactivity sleep() tearing the subconscious down can interleave
        # with a wake() spawning it back up — orphaning a live thread (its stop()
        # ref nulled) or spawning a second one that crash-loops on MotorLockHeld.
        # Re-entrant so wake()->_spawn and sleep()->_stop can take it while the
        # public method already holds it. Held only around the cheap
        # state-transition + thread start/stop bookkeeping (never around blocking
        # mic/LLM work), so contention is negligible.
        self._lifecycle_lock = threading.RLock()
        # Sleep lock (docs/SLEEP_LOCK.md) — last log time per blocked trigger so
        # the 1 s reconcile paths (urgent notify) don't spam the journal.
        self._sleep_lock_notes: dict[str, float] = {}

        # M86 — Guard mode. OFF by default; nothing here changes default
        # behaviour until the guard wake-word (alexa) toggles it on. When
        # engaged, a single daemon patrol thread becomes the sole motor driver
        # (sweeping + watching via the camera) and we set
        # ``_guard_suppress_ambient`` so the subconscious does not *also* drive
        # autonomous primitive motion against the shared handle (see
        # _guard_patrol_loop for the full safety note). Guarded by the same
        # _lifecycle_lock as the sleep/wake bookkeeping.
        self._guard_mode_active = False
        # Live lock-on state, published into the guardian-state contract so the
        # WebUI can show a "locked on: <label>" badge. Set by the patrol loop on
        # each lock-on/lose transition and cleared whenever guard disengages, so
        # like ``_guard_mode_active`` every publish path reads the truth.
        self._guard_locked_on = False
        self._guard_tracked_label: str | None = None
        # Last commanded base yaw + sweep extent (radians), published so the
        # WebUI angle slider can show the live position vs. the slider dial.
        self._guard_body_yaw: float | None = None
        self._guard_yaw_extent: float | None = None
        # Last puppet-nudge command (degrees). Relative clicks accumulate here
        # so successive nudges compound without reading back the Stewart pose.
        from ..core.motor_nudge import zero_pose as _nudge_zero
        self._nudge_pose = _nudge_zero()
        self._guard_thread: threading.Thread | None = None
        self._guard_stop = threading.Event()
        # M59.4 e-stop: when set, ALL motor writers (patrol antennas, pans,
        # finally-stow) must no-op. Issue #54: a sticky OPERATOR latch — wake,
        # sleep-lock unlock and subconscious respawn never clear it; only the
        # explicit ``enable_motors`` verb (:meth:`enable_motors`) does. While
        # set, the wake-word listener and wave-to-chat stay disarmed.
        self._motor_estop = threading.Event()
        # Issue #59 — unlocked Statue/Sleep boot with the daemon's motors
        # already off: the FIRST subconscious spawn starts resting (one-shot).
        self._boot_rest_pending = False
        self._boot_rested = False
        # Read by the subconscious/expression path to skip autonomous PRIMITIVE
        # motion while the patrol thread owns the motors (TTS announce still
        # works). Default False => zero effect when guard mode is off.
        self._guard_suppress_ambient = False
        # M86.2 — the STRONGER takeover flag. M86.1's _guard_suppress_ambient
        # only stood the antenna-idle down, but the subconscious thread was
        # still alive and writing motors via OTHER seams (queued MotionDesires,
        # the wake-up/energize on (re)spawn). With the patrol thread ALSO
        # driving the shared handle, two concurrent writers raised "Motor
        # communication error!" and killed the subconscious (observed live
        # 2026-06-05). This flag, injected into the subconscious as
        # ``motor_paused_fn``, makes it perform NO motor WRITES at all while
        # guard is engaged (announces still SPEAK, TTS-only) — so the patrol
        # thread is the genuine sole driver. Set True on guard ENTER, False on
        # EXIT, right alongside _guard_suppress_ambient. Read LIVE by the
        # injected predicate so a subconscious (re)spawned by the M77 supervisor
        # while guard is engaged comes up motor-paused. Default False => zero
        # effect when guard mode is off.
        self._guard_motor_paused = False
        # Cooperative look-at one-shot (POST /look_at): pause subconscious
        # motor writes the same way Guard does, so we never second-drive.
        self._look_at_busy = False
        self._guard_yaw_restore_pending = False
        self._chat_track_busy = False
        # Issue #259 — listening antenna indicator (Sleep / Statue). Its short
        # antenna move pauses subconscious motor writes like look-at does.
        self._antenna_indicator_busy = False
        self._antenna_ctrl = antenna_indicator.IndicatorController()
        self._antenna_indicator_thread: threading.Thread | None = None
        self._antenna_indicator_shown: dict | None = None
        # Issue #54 — cancellable look-at one-shot so sleep() can stop + join
        # it (it used to keep driving head/body goto_target after Sleep).
        self._look_at_cancel = threading.Event()
        self._look_at_thread: threading.Thread | None = None
        # M24/bug1 — the ENTER-race handshake. _guard_motor_paused stops the
        # subconscious from STARTING new motor writes once guard engages, but an
        # ALREADY in-flight non-tts_only play_move (read the pause flag a moment
        # earlier, now blocking ~2-6s) is not interrupted. This Event is SET by
        # the subconscious around such an in-flight motor write and CLEARED in a
        # finally; the patrol thread bound-waits for it to be clear before its
        # FIRST motor command (auto-body-yaw disable + first pan), so two writers
        # never hit the one ReachyMini on the ENTER transition. Injected into the
        # subconscious as ``motor_busy_event`` (mirrors motor_paused_fn). It is
        # OWNED here (long-lived) so it survives subconscious respawns: a
        # respawned subconscious re-uses the same Event the patrol is waiting on.
        self._subconscious_motor_busy = threading.Event()

        # M19 — person-detect-on-wake greeting (flag-gated, default OFF; see the
        # _wake_person_greeting_enabled() / WAKE_PERSON_GREETINGS block above).
        # Injectable seams so the path runs fully OFFLINE + deterministically in
        # tests; None => the real shared guard detector + live-contract frame
        # reader + wall clock are used at call time.
        #   _wake_person_detector: object with detect(frame, *, deep_scan=bool)
        #       -> iterable of Detection-likes (defaults to _get_guard_detector()).
        #   _wake_frame_reader:    () -> JPEG bytes | None (defaults to the
        #       live_contracts camera-frame reader).
        #   _wake_frame_mtime:     () -> mtime epoch-seconds | None (defaults to
        #       stat of the camera-frame contract file).
        #   _wake_clock:           () -> float seconds (defaults to time.time).
        self._wake_person_detector: object | None = None
        self._wake_frame_reader: "Callable[[], bytes | None] | None" = None
        self._wake_frame_mtime: "Callable[[], float | None] | None" = None
        self._wake_clock: "Callable[[], float] | None" = None

        # Volume dip on sleep / restore on wake. The ALSA PCM mixer (volume.py)
        # is a SYSTEM mixer, not the robot link — moving it opens no connection
        # and is unaffected by the single-owner motor invariant. On sleep we
        # start a DAEMON thread that fades the volume to silence over ~10 s
        # (non-blocking, so the sleep transition isn't delayed); on a GENUINE
        # wake we set the cancel Event (stopping any in-flight fade) and snap the
        # volume back to full BEFORE the greeting is enqueued, so the greeting is
        # audible. All of it is best-effort: an amixer hiccup (or amixer absent
        # on a dev box) must NEVER break a sleep/wake transition — default
        # behaviour is unchanged when the mixer can't be moved. Injected in tests.
        self._volume = volume if volume is not None else VolumeController()
        self._volume_fade_thread: threading.Thread | None = None
        self._volume_fade_cancel = threading.Event()
        # Speaker amp stage (ALSA ``PCM,1``): dropped/muted on Sleep (hiss /
        # whine source), restored on a genuine wake or chat entry. Never
        # raised while the sleep lock holds. Injected in tests.
        self._amp = amp if amp is not None else SleepAmp()

        # M59.1 — publish the live state on every transition so the WebUI's
        # _state_guardian() can report the real listening/sleeping state
        # (it was hardcoded to "unknown" before this). on_change fires
        # synchronously inside StateMachine.transition() after the lock is
        # released; our listener is best-effort and never raises.
        self.state.on_change(self._on_state_change)
        self._wave_stats_reset()

    # ---- public API ------------------------------------------------------

    def _wake_word_armed(self) -> bool:
        """True iff the wake-word listener can currently fire.

        The listener thread is alive in every state, but M59.7 lets us *disarm*
        it (stop routing mic frames to the detectors) while a conversation is
        active — the conv backend's own VAD is listening to the user then, and
        the robot's own TTS would otherwise false-trigger the wake-word. So the
        armed value is: listener exists, guardian not stopping, AND the listener
        is not paused. Exposed as a method so the publish path always reports
        the live value.
        """
        return (
            self._listener is not None
            and not self._stop.is_set()
            and self._listener.is_armed()
        )

    def _wake_word_allowed(self) -> bool:
        """Wake-word listening is **Sleep and Statue only**.

        Operator policy: no wake-word in Active, Guard, or Puppet. Sleep is
        the mic-driven path back into Active (or Guard via action words while
        still asleep). Statue (issue #48) waits for a wave OR a wake-word, so
        it arms too — but only while it is genuinely waiting (IDLE, no chat,
        not e-stopped). Guard must not re-arm (patrol owns the robot); the
        other awake modes use WebUI / conversation, not open-mic wake detection.
        """
        if self._guard_mode_active:
            return False
        # Issue #54 — never listen for a wake word while e-stopped: a false
        # hit used to clear the e-stop and re-energise the motors.
        if self._motor_estop.is_set():
            return False
        if self.state.current == State.SLEEPING:
            # Sleep lock (docs/SLEEP_LOCK.md): optionally pause the detectors
            # while locked (saves CPU). Default keeps them running so ignored
            # detections are still logged + ledgered.
            if sleep_lock.pause_listener() and self._sleep_locked():
                return False
            return True
        return (self._statue
                and self.state.current == State.IDLE
                and not self._chat_active()
                and not self._motor_estop.is_set())

    def _unload_wake_models(self) -> None:
        """Drop TFLite/ONNX detectors so Active/Guard vision can load.

        Falls back to pause() when the listener is a test double.
        """
        if self._listener is None:
            return
        try:
            unload = getattr(self._listener, "unload_models", None)
            if callable(unload):
                unload()
            else:
                self._listener.pause()
        except Exception:
            log.debug("unload wake models failed (non-fatal)", exc_info=True)

    def _load_wake_models(self) -> None:
        """Ask the listener to hold detectors again (Sleep budget)."""
        if self._listener is None:
            return
        try:
            load = getattr(self._listener, "load_models", None)
            if callable(load):
                load()
        except Exception:
            log.debug("load wake models failed (non-fatal)", exc_info=True)

    def _unload_vision(self, *, keep_pose: bool = False) -> None:
        """Drop YOLO-World + patrol YOLO before Sleep loads wake models.

        ``keep_pose`` (Statue): keep the small wave-to-chat pose model — Statue
        runs it alongside the wake-word detectors."""
        try:
            from ..guard import look_at as look_mod
            release = getattr(look_mod, "release_vision", None)
            if callable(release):
                release()
            else:
                unload = getattr(look_mod, "unload_world_model", None)
                if callable(unload):
                    unload()
        except Exception:
            log.debug("unload look-at vision failed (non-fatal)", exc_info=True)
        try:
            _release_guard_detector()
        except Exception:
            log.debug("unload guard detector failed (non-fatal)", exc_info=True)
        if keep_pose:
            return
        try:
            from ..guard.pose import release_pose_model
            release_pose_model()
        except Exception:
            log.debug("unload wave pose model failed (non-fatal)", exc_info=True)

    def _prepare_vision_budget(self) -> None:
        """Active / Guard / look-at: drop wake models, then claim vision RAM."""
        self._disarm_wake_word()
        self._unload_wake_models()
        try:
            from ..core.feature_budget import VISION, acquire
            acquire(VISION)
        except Exception:
            log.debug("acquire vision budget failed (non-fatal)", exc_info=True)

    def _prepare_wakeword_budget(self) -> None:
        """Sleep: drop YOLO, then claim wake-word RAM and load detectors."""
        self._unload_vision()
        try:
            from ..core.feature_budget import WAKEWORD, acquire
            acquire(WAKEWORD)
        except Exception:
            log.debug("acquire wakeword budget failed (non-fatal)", exc_info=True)
        self._load_wake_models()

    def _disarm_wake_word(self) -> None:
        """Pause the wake-word listener.

        Best-effort: a missing listener (tests / pre-run()) or a pause hiccup
        must never break a lifecycle transition.
        """
        if self._listener is None:
            return
        try:
            self._listener.pause()
        except Exception:
            log.debug("disarm wake-word failed (non-fatal)", exc_info=True)

    def _arm_wake_word(self) -> None:
        """Resume the wake-word listener — **only when Sleep-mode policy allows**.

        Outside Sleep (Active / Guard / Puppet / mid-chat) this is a disarm:
        callers that historically "re-armed after terminate" while awake now
        correctly leave the mic closed for wake detection.

        Also honors the persistent 'listening' master switch (dashboard mic
        on/off): when listening is disabled we keep the listener PAUSED even
        in Sleep, so no re-arm path can turn the mic on behind the operator.
        """
        if self._listener is None:
            return
        if not self._wake_word_allowed():
            try:
                self._listener.pause()
            except Exception:
                log.debug("wake-word policy disarm failed (non-fatal)",
                          exc_info=True)
            return
        try:
            from ..behaviours import listening
            if not listening.enabled():
                self._listener.pause()
                return
        except Exception:
            log.debug("listening gate check failed (non-fatal); arming",
                      exc_info=True)
        try:
            self._listener.resume()
        except Exception:
            log.debug("arm wake-word failed (non-fatal)", exc_info=True)

    def _reconcile_wake_word_sleep_only(self) -> None:
        """Belt-and-braces: keep wake-word armed iff Sleep-mode policy allows.

        Covers Guard enter, Puppet body-wake, Active, and any stale re-arm.
        Cheap; safe on the request poll + supervisor ticks.
        """
        if self._listener is None or self._stop.is_set():
            return
        try:
            armed = self._listener.is_armed()
        except Exception:
            return
        allowed = self._wake_word_allowed()
        # Master mic off always wins.
        try:
            from ..behaviours import listening
            if not listening.enabled():
                allowed = False
        except Exception:
            pass
        if allowed and not armed:
            log.info("wake-word policy: Sleep/Statue — arming")
            self._arm_wake_word()
            self._publish_state()
        elif not allowed and armed:
            log.info(
                "wake-word policy: disarm (not Sleep/Statue; guard=%s state=%s)",
                self._guard_mode_active,
                getattr(self.state.current, "value", self.state.current),
            )
            self._disarm_wake_word()
            self._publish_state()

    def _reconcile_listening_gate(self) -> None:
        """Apply the persistent 'listening' master switch each reconcile tick.

        OFF → keep the wake-word listener paused in EVERY lifecycle state
        (including SLEEPING, so the robot can't be voice-woken while the mic is
        off — wake it from the dashboard instead). ON → restore arming **only
        in Sleep** (wake-word is Sleep-mode only; Active/Guard/Puppet stay
        disarmed).

        Read live so a dashboard toggle applies within ~1-2s with no restart.
        The armed *set* is never touched, so toggling back on restores exactly
        what was armed. Best-effort: a read/probe failure leaves arming as-is."""
        if self._listener is None or self._stop.is_set():
            return
        try:
            from ..behaviours import listening
            want = listening.enabled()
        except Exception:
            return
        try:
            armed = self._listener.is_armed()
        except Exception:
            log.debug("listening reconcile is_armed probe failed", exc_info=True)
            return
        if not want:
            if armed:
                log.info("listening master switch OFF — disarming wake-word")
                self._disarm_wake_word()
                self._publish_state()
        elif not armed and self._wake_word_allowed():
            log.info("listening master switch ON — re-arming wake-word (Sleep/Statue)")
            self._arm_wake_word()  # gated, but want==True + Sleep so it resumes
            self._publish_state()
        elif armed and not self._wake_word_allowed():
            # Listening ON but not Sleep (Guard / Active / Puppet) — stay off.
            log.info("listening ON but not Sleep — keeping wake-word disarmed")
            self._disarm_wake_word()
            self._publish_state()

    def _statue_camera_due(self, now: float | None = None) -> bool:
        """In Statue, at most STATUE_CAMERA_MAX_FPS; restored on wake."""
        if not getattr(self, "_statue", False):
            return True
        now = time.monotonic() if now is None else now
        last = getattr(self, "_statue_camera_ts", 0.0)
        min_dt = 1.0 / self.STATUE_CAMERA_MAX_FPS
        if last > 0.0 and (now - last) < min_dt:
            return False
        self._statue_camera_ts = now
        return True

    def _publish_camera_frame(self, jpeg: bytes) -> bool:
        # Serialize the final write with Sleep's unlink. A camera grab or
        # encode that finishes after Sleep cannot recreate the live JPEG.
        with _camera_frame_lock:
            if self._sleeping():
                return False
            return live_contracts.write_camera_frame(jpeg)

    def _sleeping(self) -> bool:
        try:
            return self.state.current == State.SLEEPING
        except Exception:
            return False

    def _idle_rtsp_mode(self) -> bool:
        """1 fps RTSP in Statue unless chat or a live viewer is on."""
        from ..behaviours import camera_stream
        if camera_stream.live_view_active():
            return False
        conscious = getattr(self, "conscious", None)
        if conscious is not None:
            try:
                if conscious.is_active():
                    return False
            except Exception:
                pass
        return bool(getattr(self, "_statue", False) or self._sleeping())

    def _rtsp_publish_fps(self) -> float:
        """Sleep 0.2 / Statue 1 / awake 5 — existing fps-file signal (#129)."""
        from ..behaviours import camera_stream
        if self._sleeping():
            return camera_stream.RTSP_SLEEP_FPS
        if self._idle_rtsp_mode():
            return camera_stream.RTSP_IDLE_FPS
        return camera_stream.RTSP_ACTIVE_FPS

    def _reconcile_camera_stream(self, now: float | None = None) -> None:
        """Keep the operator camera stream alive without a WebUI tab.

        When the persistent stream toggle is on, publish a JPEG each tick
        (unless Guard already owns the camera) and keep the RTSP publisher
        matched to the toggle. In Statue, capture is capped at
        STATUE_CAMERA_MAX_FPS (issue #82). RTSP re-publish is 1 fps in
        Statue (issue #111) and 0.2 fps in Sleep (issue #129 last-JPEG
        hold); it restores to 5 fps on wake, chat, or live view. Sleep
        never grabs a new frame — the publisher re-sends the last live
        JPEG (or one cached dark frame). Best-effort; never raises into
        the poll loop.
        """
        try:
            from ..behaviours import camera_stream
            on = camera_stream.enabled()
            camera_stream.set_publish_fps(self._rtsp_publish_fps())
            camera_stream.ensure_publisher()
            if not on:
                return
            if getattr(self, "_guard_mode_active", False):
                return
            if self._sleeping():
                return
            if not self._statue_camera_due(now):
                return
            if self._camera_paused_for_chat():
                return
            jpeg = self._grab_live_jpeg()
            if jpeg:
                self._publish_camera_frame(jpeg)
        except Exception:
            log.debug("camera_stream reconcile failed", exc_info=True)

    def _reconcile_urgent_notify_wake(self) -> None:
        """If SLEEPING with a high/critical notify pending, stand and max volume.

        Sleep tears down the subconscious (so the drainer is not running) and
        fades PCM to 0%. Urgent announces would stay queued and inaudible.
        Body-only wake respawns the motor owner; the drainer then speaks.
        """
        # Issue #54/#56 integration: ``_estop_latched`` is a *method*. Using
        # ``getattr(self, "_estop_latched", False)`` returned the bound method
        # object (always truthy), so urgent-notify wake never ran on a real
        # Guardian. The unit test masked this by assigning a bool attribute.
        if self._estop_latched():
            return
        if getattr(self.state, "current", None) is None:
            return
        if self._sleep_locked():
            # Sleep lock (docs/SLEEP_LOCK.md): never stand / max the volume while
            # locked; the notification stays queued for the next deliberate wake.
            self._note_sleep_lock_block("urgent-notify", throttle_s=300.0)
            return
        # Issue #56: was ``from .state_machine import State`` — there is no
        # guardian.state_machine, so this raised ImportError every tick (logged
        # at DEBUG) and urgent-notify wake never worked. ``State`` is the
        # module-level import from subconscious.state_machine.
        if self.state.current != State.SLEEPING:
            return
        from ..notifications import peek_has_urgent
        if not peek_has_urgent():
            return
        log.info("urgent notification pending while SLEEPING — stand + max volume")
        self.wake(reason="urgent_notify", start_conversation=False)
        self._restore_volume_on_wake(force=True)

    # ---- M67 — live re-arm on armed-set file change -----------------------

    def _poll_wake_armed_set(self) -> bool:
        """One cheap change-detection tick for the file-backed armed-set.

        Called from the main run loop once a second. Compares the store
        file's (mtime_ns, size) signature against the last seen value; on a
        change, re-resolves the full precedence chain and — when the model
        list actually differs — swaps the listener via
        :meth:`_rearm_listener`. Returns True iff a re-arm happened.

        Re-arm latency: <=1 s poll + the old listener's stop-join (bounded
        2 s) + new detector load (~tens of ms per model) — typically <2 s,
        worst-case ~3 s. No service restart.

        Skipped entirely when the ctor pinned an explicit model set, or
        before run() has started a listener (nothing to re-arm yet).
        """
        if self._wake_models_pinned or self._listener is None:
            return False
        sig = self._wake_config_sig()
        if sig == self._wake_armed_sig:
            return False
        self._wake_armed_sig = sig
        new_models = resolve_wake_models()
        if new_models == self.wake_models:
            log.info("armed-set file changed but resolves to the current "
                     "set %s — listener kept", self.wake_models)
            return False
        return self._rearm_listener(new_models)

    def _wake_config_sig(self) -> object:
        """Armed-set file + user-setting wake_words (issue #111)."""
        setting = None
        try:
            from ..core import user_settings
            setting = user_settings.get("wake_words")
        except Exception:
            setting = None
        return (wake_armed_set.file_signature(), setting)

    def _rearm_listener(self, new_models: list[str]) -> bool:
        """Swap the live listener for one armed with ``new_models``.

        Runs under ``_lifecycle_lock`` so it can't interleave with a
        sleep()/wake() that pauses/resumes the listener mid-swap. The
        replacement CARRIES OVER the two pieces of live listener state:

          * the M59.7 arm gate — a swap during an active conversation must
            come up PAUSED, or the robot's own TTS could false-trigger it;
          * the M89 sleep→wake sensitivity schedule (shared instance, via
            the listener's ``sensitivity=`` ctor arg) — a swap during the
            post-sleep lockout/ramp must not reset the curve.

        Best-effort: any failure leaves whatever listener is currently
        assigned running and returns False (next file change retries).
        """
        with self._lifecycle_lock:
            old = self._listener
            if old is None:
                return False
            try:
                new = self._listener_factory(
                    new_models, on_detected=self._on_wake_event,
                    on_stop=self._on_stop_event,
                    sensitivity=old.sensitivity_schedule,
                )
                if not old.is_armed():
                    new.pause()
                wanted = getattr(old, "models_wanted", None)
                if callable(wanted) and not wanted():
                    unload = getattr(new, "unload_models", None)
                    if callable(unload):
                        unload()
                elif not self._wake_word_allowed():
                    unload = getattr(new, "unload_models", None)
                    if callable(unload):
                        unload()
                old.stop()
                self._listener = new
                self._attach_listener_taps()
                new.start()
            except Exception:
                log.exception("listener re-arm failed; keeping current set %s",
                              self.wake_models)
                return False
            previous = self.wake_models
            self.wake_models = list(new_models)
            self.wake_model = self.wake_models[0]
            log.info("listener re-armed on armed-set change: %s -> %s",
                     previous, self.wake_models)
            # Republish so the WebUI badge reflects the (possibly changed)
            # armed flag of the fresh listener immediately.
            self._publish_state()
            return True

    def _engage_sleep_sensitivity(self) -> None:
        """M89 — start the sleep→wake sensitivity curve on the listener.

        Called from ``sleep()`` right after the M82 re-arm so the curve begins
        the moment we go to sleep: a hard lockout (no wake at all for ~10 s),
        then a least-sensitive plateau, then a slow ramp back to normal. Best-
        effort: a missing listener (tests / pre-run()) or any hiccup must never
        break the sleep transition. Passes ``time.monotonic()`` to match the
        listener's own detection clock.
        """
        if self._listener is None:
            return
        try:
            self._listener.on_sleep(time.monotonic())
        except Exception:
            log.debug("engage sleep sensitivity failed (non-fatal)", exc_info=True)

    def _clear_sleep_sensitivity(self) -> None:
        """M89 — clear the sleep→wake sensitivity curve on the listener.

        Called the instant a genuine wake is accepted (``wake()`` and every
        accepted wake event) so the resulting session is never suppressed by a
        still-decaying curve and the NEXT sleep restarts it fresh. Idempotent;
        best-effort so it can never break a wake transition.
        """
        if self._listener is None:
            return
        try:
            self._listener.on_wake()
        except Exception:
            log.debug("clear sleep sensitivity failed (non-fatal)", exc_info=True)


    def _record_statue_torque(self, resting: bool) -> None:
        # Runs on the motor owner. Do not take the guardian lifecycle lock:
        # the guardian can be joining this motor thread during Sleep.
        if self._statue and not self._stop.is_set():
            self._record_mode("motor_rest" if resting else "motor_wake", resting=resting)

    def _publish_state(self, state_value: str | None = None) -> None:
        """Best-effort publish of the current lifecycle state (M59.1).

        Wrapped so a write failure (e.g. /tmp not writable) can never crash a
        transition or the poll loop. ``write_guardian_state`` is itself
        no-raise, but the State→str conversion + listener invocation are
        belt-and-braces guarded here too.

        M24/bug7 — ALWAYS carry the live ``guard_mode_engaged`` flag.
        ``write_guardian_state`` writes a FRESH payload (full overwrite, not a
        read-merge) and ``guard_mode_engaged`` DEFAULTS to False, so any publish
        that omitted it CLOBBERED a previously-published True back to False. Every
        state transition fires this via the on_change listener, and
        ``terminate_conv`` calls it explicitly — so a transition / e-stop while
        guard was engaged silently flipped the published flag to False, which the
        WebUI reads as the privacy/availability gate (it BREAKS the in-flight
        camera MJPEG stream the instant it reads false) even though the patrol
        thread is still driving the motors + camera. Reading
        ``self._guard_mode_active`` here keeps EVERY publish path truthful.
        """
        try:
            cur = state_value if state_value is not None else self.state.current.value
            live_contracts.write_guardian_state(
                cur, wake_word_armed=self._wake_word_armed(),
                guard_mode_engaged=self._guard_mode_active,
                guard_locked_on=self._guard_locked_on,
                guard_tracked_label=self._guard_tracked_label,
                guard_body_yaw=self._guard_body_yaw,
                guard_yaw_extent=self._guard_yaw_extent,
                sleep_locked=self._published_sleep_locked(),
                motor_estop=self._motor_estop.is_set(),
                wake_origin=self._wake_origin,
                person_absent_s=self.person_absent_s(),
                statue=bool(getattr(self, "_statue", False)),
                noise_wake_listening=self._noise_wake_listening(),
                antenna_indicator=getattr(self, "_antenna_indicator_shown",
                                          None),
            )
        except Exception:
            log.debug("publish guardian state failed (non-fatal)", exc_info=True)

    @staticmethod
    def _published_sleep_locked() -> bool:
        try:
            return bool(sleep_lock.is_locked())
        except Exception:
            return False

    def _on_state_change(self, from_state, to_state) -> None:
        """StateMachine.on_change listener — publish the new state (M59.1)."""
        try:
            self._publish_state(to_state.value)
        except Exception:
            log.debug("on_state_change publish failed (non-fatal)", exc_info=True)
        # M50.3.1 — append one row to the persistent guardian state-history
        # ledger so the WebUI activations timeline shows real transitions
        # (from->to), not just the current snapshot. Best-effort; the writer
        # never raises, the guard here is belt-and-braces.
        try:
            live_contracts.append_guardian_state_event(
                from_state=from_state.value, to_state=to_state.value,
            )
        except Exception:
            log.debug("on_state_change history append failed (non-fatal)", exc_info=True)

    def run(self) -> int:
        """Blocking; runs until stopped."""
        _register_live(self)
        log.info("guardian starting (initial state=%s)", self.state.current.value)

        # On-boot mode: the operator picks what the robot does on power-up —
        # 'statue' (default: stand still, wait for a wave or wake-word, NO
        # chat), 'awake' (IDLE + auto-chat), 'guard' (vacation sentry — enter
        # guard once the subconscious has energised the motors), 'sleep' (rest
        # until a wake-word) or 'disabled' (sleep + mic off). Read once, up
        # front: Statue must be set BEFORE the listener budget decision below
        # so the wake-word detectors load and stay armed. Best-effort.
        try:
            from ..guard import boot as guard_boot
            _boot_mode = guard_boot.mode()
        except Exception:
            # Issue #54 — match guard.boot.DEFAULT_MODE: a broken read must
            # not auto-start a chat ("awake") when the default is Statue.
            log.exception("boot-mode read failed (non-fatal); defaulting to statue")
            _boot_mode = "statue"
        # No chat can be live at guardian start: a "listening held by
        # conversation" lock left by a restart mid-chat would keep the
        # wake-word mic master switch off (deaf in Statue/Sleep). Restore it.
        self._restore_stale_listening_hold()
        # Issue #64 — wake words are armed by default at EVERY boot. A stale
        # non-voice ``listening=off`` (old dashboard toggle / crashed hold)
        # used to keep the listener paused for days (wake_word_armed=false).
        self._reset_stale_listening_off()
        # Persisted e-stop (issue #54 latch, now on disk): restore it FIRST so
        # every writer spawned below is gated, then make sure torque is off.
        estop_restored = self._restore_persisted_estop()
        # Sleep lock (docs/SLEEP_LOCK.md): a lock persisted by a previous run
        # wins over the boot mode — boot straight into SLEEPING without ever
        # spawning the subconscious. The guardian never energises here, but
        # the DAEMON does on its own start (wake_up_on_start), so after a
        # reboot the locked boot must actively torque the motors off (see
        # _apply_boot_sleep_lock). Must run BEFORE the Statue decision +
        # listener budget below.
        sleep_locked_boot = self._apply_boot_sleep_lock()
        if sleep_locked_boot:
            _boot_mode = "sleep_locked"
        elif estop_restored:
            self._boot_torque_off("boot:estop_latched")
        statue_boot = self._apply_boot_statue(_boot_mode)
        if estop_restored and statue_boot:
            # Same as kill_motors: e-stop excludes Statue.
            self._drop_statue("estop")
        # Issue #59 — boot listening with the motors off: an unlocked Statue /
        # Sleep boot whose daemon left the motors disabled
        # (--no-wake-up-on-start) starts the subconscious RESTING; the wake
        # word / wave energise and stand up. Daemon-enabled boots unchanged.
        boot_rest = False
        if not sleep_locked_boot and _boot_mode in ("statue", "sleep", "disabled"):
            boot_rest = self._daemon_motor_mode() == daemon_motors.MODE_DISABLED
            if boot_rest:
                log.info("boot mode = %s with daemon motors disabled — "
                         "starting rested (wake word / wave stands up)",
                         _boot_mode)
        self._boot_rest_pending = boot_rest
        self._boot_rested = boot_rest

        # Listener thread is always alive (mic + ambient RMS). Detectors
        # themselves are Sleep-only — Active/Guard unload them so YOLO can
        # load. Pass the full list so all configured wake models load in
        # parallel when Sleep holds the budget.
        self._listener = self._listener_factory(
            self.wake_models, on_detected=self._on_wake_event,
            on_stop=self._on_stop_event,
        )
        self._attach_listener_taps()
        if self._wake_word_allowed() or sleep_locked_boot:
            self._prepare_wakeword_budget()
        else:
            # Unload *before* start() so _loop never instantiates TFLite.
            self._prepare_vision_budget()
        self._listener.start()
        # Wake-word is Sleep-only: if we boot awake (Active) or into Guard,
        # pause detection immediately so open-mic doesn't fire outside Sleep.
        if not self._wake_word_allowed():
            self._disarm_wake_word()
        # M67 — baseline the armed-set file signature AFTER the listener is
        # up so the poll below only reacts to changes made from now on.
        self._wake_armed_sig = self._wake_config_sig()
        if sleep_locked_boot:
            # Same resting setup sleep() does (minus the subconscious
            # teardown — it was never spawned): sensitivity curve + fade the
            # speaker down (ExecStartPre resets PCM to 100% on every start).
            self._engage_sleep_sensitivity()
            self._amp_remember()
            self._start_volume_fade_to_silence()   # then mutes the amp

        # #201 — import the heavy chat/vision modules now, while nobody is
        # talking, instead of mid-chat where their GIL stalls overflow the
        # 48 ms mic buffer and drop the user's words.
        try:
            from ..core import warm_imports
            warm_imports.boot_warmup()
        except Exception:
            log.warning("warm imports: could not start at boot", exc_info=True)

        # M59.1 — publish once at startup so the WebUI shows the real state
        # before any transition happens (e.g. boot-into-IDLE). MUST come
        # AFTER the listener is assigned + started: _wake_word_armed() reads
        # self._listener, so publishing earlier reports wake_word_armed=false,
        # and with no subsequent transition in IDLE that stale value would
        # never get corrected.
        self._publish_state()

        # Bootstrap the activity file mtime to "now" so the inactivity timer
        # starts counting from boot, not from "infinity ago" — without this,
        # a fresh guardian that has no /tmp/reachy-activity.ts immediately
        # sleeps the system on the first inactivity-loop tick (
        # last_user_event_age() returns +inf for a missing file).
        try:
            self.touch_activity()
        except Exception:
            log.exception("could not touch activity file at startup; "
                          "inactivity timer may sleep immediately")

        # Inactivity timer (NOT a liveness watchdog — see _inactivity_loop
        # docstring). Runs while NOT SLEEPING.
        self._inactivity_thread = threading.Thread(
            target=self._inactivity_loop, name="guardian-inactivity-timer",
            daemon=True,
        )
        self._inactivity_thread.start()
        # Backwards-compat alias so existing references still resolve.
        self._watchdog_thread = self._inactivity_thread

        # Issue #56 (C2): a request queue left by a previous (crashed) run must
        # not replay — a stale wake/sleep surprising the household after a
        # restart. A file written in the last few seconds is kept.
        try:
            dropped = live_contracts.discard_stale_guardian_requests(
                self.STALE_REQUEST_MAX_AGE_S)
            if dropped:
                log.warning("discarded %d stale guardian request(s) from a "
                            "previous run: %s", len(dropped), dropped)
        except Exception:
            log.debug("stale request discard failed (non-fatal)", exc_info=True)
        # Sleep lock × request queue (issues #55/#56): a leftover ``wake`` whose
        # file mtime was refreshed by a post-restart ``kill_motors`` append would
        # otherwise clear the lock on the first poll tick. While locked at boot,
        # keep only priority verbs (e-stop); drop everything else.
        if sleep_locked_boot:
            try:
                dropped = live_contracts.retain_priority_guardian_requests()
                if dropped:
                    log.warning("sleep-locked boot: dropped %d non-priority "
                                "request(s) so they cannot clear the lock: %s",
                                len(dropped), dropped)
            except Exception:
                log.debug("sleep-locked request filter failed (non-fatal)",
                          exc_info=True)

        # WebUI POST /sleep + /wake drop a request file we poll. Cheap IPC for
        # the sidecar UI -> in-process guardian path.
        self._request_thread = threading.Thread(
            target=self._request_poll_loop, name="guardian-requests", daemon=True,
        )
        self._request_thread.start()

        # M77 — subconscious liveness supervisor. The subconscious is an
        # in-process daemon thread; if its run() raises (e.g. a daemon
        # connection drop) the thread just dies and nothing respawns it,
        # leaving the robot armed-but-inert. This loop respawns it whenever it
        # finds it dead while the guardian is awake.
        self._supervisor_thread = threading.Thread(
            target=self._subconscious_supervisor_loop,
            name="guardian-subconscious-supervisor", daemon=True,
        )
        self._supervisor_thread.start()

        # M84 — async agent-run callback watcher. Polls pending_agent_runs.json
        # for submitted Hermes runs and delivers results as notifications.
        self._agent_run_watcher_thread = threading.Thread(
            target=self._agent_run_watcher_loop,
            name="guardian-agent-run-watcher", daemon=True,
        )
        self._agent_run_watcher_thread.start()

        # Active mode — self-initiate a conversation on a noise breach (no wake
        # word) + exit if the webcam sees no one. Inert unless the (default-OFF)
        # toggle is on; the loop just reads noise + ticks the controller.
        self._active_mode_thread = threading.Thread(
            target=self._active_mode_loop,
            name="guardian-active-mode", daemon=True,
        )
        self._active_mode_thread.start()

        # Wave-to-chat (issue #48) — wave at the robot to start a chat. Inert
        # unless enabled, awake-but-idle, and pose weights are on disk.
        self._wave_thread = threading.Thread(
            target=self._wave_loop, name="guardian-wave-to-chat", daemon=True,
        )
        self._wave_thread.start()

        # On-boot mode (read at the top of run()).
        if _boot_mode == "guard":
            log.info("boot mode = guard — will enter guard once motors are up")
            threading.Thread(
                target=self._boot_into_guard,
                name="guardian-guard-on-boot", daemon=True,
            ).start()
        elif _boot_mode in ("sleep", "disabled"):
            # 'disabled' is 'sleep' + the wake-word mic OFF: turn off the
            # persistent 'listening' master switch first (the reconcile gate then
            # keeps the listener paused), then go to sleep. The robot powers on
            # silent + deaf; only the dashboard can bring it back.
            if _boot_mode == "disabled":
                try:
                    from ..behaviours import listening
                    listening.set_enabled(False)
                    log.info("boot mode = disabled — wake-word mic turned off")
                except Exception:
                    log.exception("boot mode disabled: could not disable "
                                  "listening (non-fatal)")
            log.info("boot mode = %s — will go to sleep once motors are up",
                     _boot_mode)
            threading.Thread(
                target=self._boot_into_sleep,
                name="guardian-sleep-on-boot", daemon=True,
            ).start()
        # 'statue' → already applied above (no chat below); 'awake' → IDLE +
        # the boot conversation below.

        # Close the boot window: the listener started ARMED above, but if the
        # 'listening' master switch is off — including a 'disabled' boot, which
        # just turned it off — the wake-word must NOT be live even for the few
        # seconds until the periodic reconcile loop's first tick (that gap let a
        # wake slip through on boot). Disarm NOW so the mic is off from the very
        # first frame. Direct (not via _reconcile_listening_gate) so it runs
        # regardless of loop/stop state. Best-effort.
        try:
            from ..behaviours import listening as _listening
            if not _listening.enabled():
                self._disarm_wake_word()
                self._publish_state()
        except Exception:
            log.debug("boot listening-gate disarm failed (non-fatal)", exc_info=True)

        # Boot chime — a short "I'm up" tone so the operator knows the robot came
        # online even on a silent (disabled/sleep) boot. Played in a daemon
        # thread (off the desire queue) so synth/play never blocks the run loop.
        # Persistent toggle, default on.
        try:
            from ..behaviours import boot_chime
            if boot_chime.enabled():
                log.info("boot chime enabled — playing startup cue")
                threading.Thread(target=boot_chime.play,
                                 name="guardian-boot-chime", daemon=True).start()
            else:
                log.info("boot chime disabled — no startup cue")
        except Exception:
            log.exception("boot chime hook failed (non-fatal)")

        # M55.2 — pre-synthesise every wake greeting under the current
        # persona's voice so the first wake-event after boot doesn't pay
        # the 1-3s piper synth cost. Daemon thread; failure of any single
        # phrase doesn't block the others, and failure of the whole job
        # just means the executor falls through to live synth (degraded
        # but not broken).
        self._wake_prebuild_thread = threading.Thread(
            target=self._prebuild_wake_cache_worker,
            name="guardian-wake-prebuild",
            daemon=True,
        )
        self._wake_prebuild_thread.start()

        # M55.2 — also subscribe to persona-change events. The wake-event
        # path has a lazy re-synth too (covers cases where the persona was
        # changed externally without going through set_current_persona),
        # but listening here makes the WebUI Persona-tab switch fast:
        # by the time the user hits "wake" the cache is already current.
        try:
            on_persona_changed(self._on_persona_changed)
        except Exception:
            log.exception("could not subscribe to persona-change events; "
                          "wake-cache will rely on lazy re-synth only")

        # Initial transition based on starting state. NOTE: we deliberately do
        # NOT disarm the wake-word here. A boot-into-awake guardian is "awake
        # but idle" — the wake-word stays armed (and the panel must report it
        # so, per the M59.1 regression). Disarm happens only on an actual
        # wake() that kicks off a conversation; re-arm on sleep()/terminate_conv.
        if self.state.current != State.SLEEPING:
            self._spawn_subconscious()
            # Boot-awake == Active mode (not guard/sleep): conversation is
            # allowed. Statue boot (issue #48) deliberately does NOT start a
            # chat — a wave or a wake-word does.
            if statue_boot:
                log.info("boot mode = statue — waiting for a wave or wake word "
                         "(no chat)")
            else:
                self._start_conversation(reason="boot")
            # M74 — on boot (awake), wake-animate + announce the full set of
            # available wake-words and what each one does. Best-effort: a
            # failure here must never block the run loop. The subconscious we
            # just spawned drains these desires once it has energised the
            # motors + connected. Suppressed for the resting boot modes
            # ('sleep'/'disabled') — the _boot_into_sleep worker rests the robot
            # as soon as the motors are up, so a wake-flick + capability spiel
            # would be noise.
            # Issue #59 — nor on a rested boot: the flick is a motor desire
            # and would energise the robot we just booted torque-off.
            if _boot_mode not in ("sleep", "disabled") and not boot_rest:
                try:
                    self._enqueue_wake_ack_flick()
                    from .boot_announce import active as _boot_announce_active
                    if _boot_announce_active():
                        self._enqueue_announce_desire(
                            self._capability_announcement(), reason="boot",
                        )
                except Exception:
                    log.exception("boot announce enqueue failed (non-fatal)")

        self._record_mode("boot")
        # Main loop waits 1 s per tick; the work happens in event handlers.
        # M67 — each tick also runs the cheap armed-set change check (one
        # stat()); on a file change the listener is swapped in-place, so a
        # WebUI save applies in ~1 s + the old listener's stop-join (<=2 s)
        # — worst-case ~3 s, NO service restart.
        last_beat = time.monotonic()
        while not self._stop.is_set():
            self._stop.wait(1.0)
            try:
                self._poll_wake_armed_set()
            except Exception:
                log.exception("armed-set poll raised; continuing")
            # Issue #259 — listening antenna indicator (Sleep / Statue).
            try:
                self._antenna_indicator_tick()
            except Exception:
                log.debug("antenna indicator tick raised; continuing",
                          exc_info=True)
            # Issue #56 (C6): heartbeat so the WebUI can tell live from dead.
            if time.monotonic() - last_beat >= self.HEARTBEAT_S:
                last_beat = time.monotonic()
                try:
                    if not live_contracts.touch_guardian_heartbeat():
                        self._publish_state()
                except Exception:
                    log.debug("guardian heartbeat failed (non-fatal)",
                              exc_info=True)

        log.info("guardian stopping")
        try:
            # Shutdown hook (live 2026-10-12): animate the sleeping position
            # BEFORE the teardown drops torque. Without this a systemctl
            # stop/restart shut down mid-pose and Reachy's head simply
            # COLLAPSED — the motors were de-energised under gravity with no
            # goto_sleep first. Mirrors sleep(): stop the motor owner first,
            # then goto_sleep + disable on the shared handle (never fighting a
            # live writer). Skipped when already SLEEPING (sleep() already
            # rested us) or e-stopped, and never goto_sleeps a robot the
            # daemon left disabled (that would re-energise it — issue #59).
            svc = self._subconscious
            self._stop_conversation(reason="shutdown")
            self._stop_subconscious()
            try:
                if (self.state.current != State.SLEEPING
                        and not self._motor_estop.is_set()):
                    _rested = bool(getattr(svc, "rested_on_shutdown", False)) \
                        or svc is None
                    if self._daemon_motor_mode() == daemon_motors.MODE_DISABLED:
                        _rested = True
                    self._ensure_torque_off("shutdown", animate=not _rested,
                                            rested=_rested)
            except Exception:
                log.debug("shutdown sleep-pose animate failed (non-fatal)",
                          exc_info=True)
            if self._listener is not None:
                self._listener.stop()
        finally:
            # Issue #56 (C6): never leave a "live" state file behind.
            try:
                live_contracts.mark_guardian_stopped()
            except Exception:
                log.debug("mark guardian stopped failed", exc_info=True)
            mode_history.mode("unknown", "other")
            _unregister_live(self)
        return 0

    def stop(self) -> None:
        self._stop.set()
        self._notify_wave_loop()
        _unregister_live(self)

    def sleep(self, reason: str = "manual", *, lock: bool | None = None) -> bool:
        """Transition to SLEEPING.

        M73: serialised under ``_lifecycle_lock`` so it can't interleave with a
        concurrent ``wake()`` from the wake-word thread (which would otherwise
        respawn the subconscious we're tearing down).

        ``lock``: ``None`` keeps the existing should-lock-for(reason) policy.
        ``False`` never sets the sleep lock (issue #89 motors-off Statue rest
        reuses Sleep's full rest without locking).
        """
        with self._lifecycle_lock:
            try:
                self._anim_handoff.abort("sleep")
            except Exception:
                log.debug("anim-handoff abort on sleep failed", exc_info=True)
            if self.state.current == State.SLEEPING:
                log.info("sleep: already SLEEPING")
                with _camera_frame_lock:
                    live_contracts.clear_camera_frame()
                # Sleep lock (docs/SLEEP_LOCK.md): an explicit sleep while
                # already asleep still (re-)locks.
                if lock is not False and not sleep_lock.is_regular_locked():
                    self._set_sleep_lock(reason)
                    if sleep_lock.is_locked():
                        self._arm_wake_word()  # honours pause-listener knob
                        self._publish_state()
                self._amp_down_for_sleep()
                return True
            log.info("sleep: entering SLEEPING (reason=%s)", reason)
            # M86 — if guard mode is engaged, tear it down on the way to sleep:
            # don't leave guard_mode_engaged=True (and a gated-open camera
            # stream) with no patrol thread driving it. Done first so the patrol
            # thread stops touching the motors before we disengage them below.
            if self._guard_mode_active:
                log.info("sleep: guard mode engaged — stopping patrol + clearing flag")
                self._exit_guard_mode("sleep")
            try:
                from ..core.motor_nudge import zero_pose
                self._nudge_pose = zero_pose()
            except Exception:
                self._nudge_pose = {}
            # Issue #54 — stop + join the look-at one-shot so it can't keep
            # driving head/body after Sleep, and so its motor-pause flag can't
            # make the subconscious skip goto_sleep/disable on teardown.
            self._cancel_look_at("sleep")
            # 1. conversation is Active-only — hang up before resting
            self._stop_conversation(reason=f"sleep:{reason}")
            # 2. graceful stop subconscious
            svc = self._subconscious
            self._stop_subconscious()
            # 2b. Issue #54 — ALWAYS end torque-off: the teardown skips its
            # goto_sleep/disable while motor-paused (wedged patrol / look-at),
            # and a join timeout leaves it half done. Disable on the shared
            # handle and publish rest.
            _rested = bool(getattr(svc, "rested_on_shutdown", False))
            if not _rested and (self._daemon_motor_mode()
                                == daemon_motors.MODE_DISABLED):
                # Issue #59 — goto_sleep would re-energise a resting robot.
                _rested = True
            self._ensure_torque_off("sleep", animate=not _rested,
                                    rested=_rested or svc is None)
            # 3. Mark SLEEPING first so wake-word Sleep-only policy allows arm.
            if not self.state.transition(State.SLEEPING, reason=f"sleep:{reason}"):
                return False
            with _camera_frame_lock:
                live_contracts.clear_camera_frame()
            self._notify_wave_loop()
            self._sleep_since_mono = time.monotonic()
            # 3a. Sleep lock (docs/SLEEP_LOCK.md): persist BEFORE arming so the
            # arm below sees it; only a deliberate wake clears it.
            # Issue #89: motors-off Statue rest reuses this full rest with
            # ``lock=False`` so the request cannot deafen the robot.
            if lock is not False:
                self._set_sleep_lock(reason)
            # Sleep excludes Statue (no wave detector while resting); the
            # wakeword budget below also releases the pose model.
            self._drop_statue("sleep")
            # 4. Sleep is the only mode with wake-word armed (mic path back).
            # Drop YOLO first so the TFLite pool has RAM, then arm.
            # Re-publish after arm so wake_word_armed=True (transition publish
            # ran while still disarmed).
            self._prepare_wakeword_budget()
            self._arm_wake_word()
            self._publish_state()
            # 4b. M89 — engage the sleep→wake sensitivity curve right after the
            # re-arm: a hard ~10 s lockout, then a least-sensitive plateau,
            # then a slow ramp back to normal. Together with the detector reset
            # on re-arm this stops a stray "okay nabu" from the tail of the
            # user's "goodnight" bouncing the robot straight back awake.
            self._engage_sleep_sensitivity()
            self._record_mode(mode_history.trigger(reason))
            # 4c. fade the ALSA volume down to silence in the background. Covers
            # both the manual/WebUI sleep and the idle/auto-sleep path (the
            # inactivity timer commits its sleep through this method). Non-
            # blocking + best-effort, so the sleep transition is never delayed or
            # broken by the ~10 s fade; a genuine wake cancels it.
            # 4c'. speaker amp (PCM,1): remember its level now; the fade
            # thread mutes it once the fade is done.
            self._amp_remember()
            self._start_volume_fade_to_silence()
            # 4d. M27 — nudge the live mood toward winding-down. Best-effort
            # bookkeeping (same contract as the activity diary): mood must
            # never break a sleep transition.
            try:
                from ..expression.mood_state import record_event
                record_event("going_to_sleep")
            except Exception:
                log.debug("mood record_event(going_to_sleep) failed (non-fatal)",
                          exc_info=True)
            return True

    def wake(self, reason: str = "manual", *,
             start_conversation: bool = True,
             deliberate: bool = False) -> bool:
        """Transition out of SLEEPING into IDLE/LISTENING (with subconscious back up).

        M73: serialised under ``_lifecycle_lock``. The SLEEPING guard is now
        re-checked *inside* the lock so two wake events (or a wake racing a
        sleep) can't both pass the check and double-spawn the subconscious.

        If already awake (e.g. UI mode switch while IDLE), we still play a
        small wake-ack flick so clicking mode tabs always gives a visible
        body animation as feedback.

        ``start_conversation`` (default True): Active-mode path starts chat.
        Pass False for body-only wakes (Puppet tools, motor re-energize) —
        conversation is restricted to Active mode only.

        ``deliberate`` (docs/SLEEP_LOCK.md): True only for an explicit operator /
        user wake (the ``wake`` verb — WebUI Wake / ``POST /wake``). It clears
        the sleep lock. Every other caller (wake-words, urgent notify,
        reset_head, …) is refused while the lock is set: returns False and
        the robot stays asleep with the motors untouched.
        """
        with self._lifecycle_lock:
            if self._sleep_locked() and not deliberate:
                self._note_sleep_lock_block(f"wake({reason})")
                return False
            if deliberate:
                try:
                    from ..audio import night_volume
                    night_volume.note_held_wake_if_night()
                except Exception:
                    log.debug("note_held_wake on deliberate wake failed",
                              exc_info=True)
            if deliberate and self._clear_sleep_lock(f"wake:{reason}"):
                self._publish_state()
            if self.state.current != State.SLEEPING:
                if deliberate:
                    self.note_engagement("web_ui")
                log.info("wake: not SLEEPING (current=%s) — ack flick for mode switch", self.state.current.value)
                # Issue #54: a wake NEVER lifts the operator e-stop (only the
                # enable_motors verb does). Out of a Statue rest, ask the
                # subconscious to re-energise before anything moves.
                if self._motor_estop.is_set():
                    log.warning("wake: e-stop latched — motors stay OFF until "
                                "enable_motors")
                else:
                    self._ensure_motors_energized(f"wake-awake:{reason}")
                try:
                    self._enqueue_wake_ack_flick()
                except Exception:
                    log.debug("wake ack flick (non-sleep) failed (non-fatal)", exc_info=True)
                # Already awake: no state hop (IDLE stays IDLE). Optionally
                # start chat when asked and Active policy allows (Active tab
                # after leaving Guard; wake-word re-summon).
                self._anim_handoff_clear()
                if start_conversation:
                    self._start_conversation(reason=f"wake-awake:{reason}")
                return True
            log.info("wake: leaving SLEEPING (reason=%s, start_conv=%s)",
                     reason, start_conversation)
            self._record_wake_origin(reason, deliberate=deliberate)
            self._anim_handoff_clear()
            # M89 — a genuine wake is being accepted: clear the sleep→wake
            # sensitivity curve NOW so it can't suppress the session we're about
            # to start, and so the next sleep restarts the curve fresh rather
            # than resuming a partially-ramped one. Idempotent + best-effort.
            self._clear_sleep_sensitivity()
            # Volume: a genuine wake-word was accepted — cancel any in-flight
            # sleep fade and snap the ALSA volume back to full so the greeting we
            # enqueue below (step 3) is audible. MUST run before that enqueue.
            # Best-effort; never breaks the wake path.
            try:
                self._restore_volume_on_wake(force=start_conversation)
            except TypeError:
                self._restore_volume_on_wake()
            # 1. transition state first
            if not self.state.transition(State.IDLE, reason=f"wake:{reason}"):
                return False
            self._notify_wave_loop()
            # 1b. Leaving Sleep: drop wake models BEFORE any vision (look-at,
            # guard patrol, optional person-on-wake YOLO) can load.
            self._prepare_vision_budget()
            # 2. respawn subconscious; motors will be re-energized on connect.
            # Issue #54: a prior operator e-stop is NOT cleared by a wake —
            # the respawned service inherits the latch and stays torque-off
            # until the explicit enable_motors verb.
            if self._motor_estop.is_set():
                log.warning("wake: e-stop latched — waking with motors OFF "
                            "(send enable_motors to re-energise)")
            self._spawn_subconscious()
            # Rise from the sleep cradle to upright / looking ahead BEFORE
            # any greet or flick so a mode tab out of Sleep is not chin-down.
            try:
                self._enqueue_look_ahead()
            except Exception:
                log.debug("look-ahead enqueue failed (non-fatal)", exc_info=True)
            # 3. enqueue a wake intent so the user knows we heard them — gesture
            # PLUS a short varied utterance. The greeting cycles through
            # WAKE_GREETINGS so adjacent wakes don't repeat the same line. Pre-fix
            # behaviour was a silent gesture only; user feedback was "have it say
            # something on wake". Skip spoken greet when body-only (no chat).
            if start_conversation:
                self._enqueue_greet_desire(reason=f"wake:{reason}")
            else:
                try:
                    self._enqueue_wake_ack_flick()
                except Exception:
                    pass
            # 4. Conversation is Active-only. Body-only wakes (Puppet) leave
            # chat stopped. The hook waits for awake posture before realtime.
            if start_conversation:
                self._start_conversation(reason=f"wake:{reason}")
                # 5. M59.7 — chat live: disarm wake-word so mic goes to VAD.
                self._disarm_wake_word()
                # 6. move to LISTENING
                self.state.transition(State.LISTENING, reason=f"wake:{reason}:listening")
            else:
                # Sleep-only wake-word: leaving Sleep for Puppet/body-only
                # must disarm immediately (same as help-wake). Do not leave
                # the listener armed in IDLE until a later reconcile tick.
                self._disarm_wake_word()
                self._publish_state()
            self._record_mode(mode_history.trigger(reason))
            # 7. M27 — a genuine wake is arousing/engaging: nudge the live
            # mood. Best-effort bookkeeping (same contract as the activity
            # diary): mood must never break the wake path.
            try:
                from ..expression.mood_state import record_event
                record_event("wake")
            except Exception:
                log.debug("mood record_event(wake) failed (non-fatal)",
                          exc_info=True)
            return True

    def _enqueue_greet_desire(self, reason: str) -> None:
        """Enqueue the wake-greet desire — the active persona *announcing itself*.

        Shared by ``wake()`` (SLEEPING -> IDLE -> LISTENING path) and by
        ``_on_wake_event()`` when the state is already IDLE and the user is
        re-summoning the robot. ``reason`` is currently only used in debug
        logging.

        Since 2026-05-29 each wake-word summons a distinct persona (see
        ``_activate_persona_for_wake``), so the greeting is the persona's
        *self-announcing* line ("Nabu here." / "Boris is awake...") spoken in
        that persona's own voice — the user immediately knows who they woke.
        Falls back to a generic ``WAKE_GREETINGS`` line if the persona has no
        greeting configured.
        """
        try:
            p = current_persona()
        except Exception:
            log.exception("current_persona() failed; using generic greeting")
            p = None
        text = (p.greeting if p and getattr(p, "greeting", None) else _next_wake_greeting())
        voice = p.voice if p else None
        announce_engine = None
        # Issue #149: greet through the pinned network (Breeze) voice;
        # piper is the offline fallback via get_engine cascade.
        try:
            from ..tts.engines import network_configured
            from ..core.processing_scope import allows
            if network_configured() and (
                allows("wake_ack", "lan") or allows("wake_ack", "cloud")
            ):
                announce_engine = "network"
                voice = None
        except Exception:
            log.debug("network TTS probe failed; greet will use piper fallback",
                      exc_info=True)
        # M19 — if the person-detect-on-wake greeting is enabled (default OFF)
        # AND a person is visible in the most-recent camera frame, prepend a
        # short greeting variant ("Human! <persona line>"). Best-effort +
        # time-bounded inside the helper; flag-off makes this a single cheap
        # env read and the enqueue below stays byte-identical to pre-M19.
        if _wake_person_greeting_enabled():
            text = self._maybe_prepend_person_greeting(text)
        log.debug("enqueue greet desire (reason=%s persona=%s voice=%s)",
                  reason, getattr(p, "name", "?"), voice)
        self.queue.enqueue(MotionDesire(
            source="reaction", intent="greet", prosody="warm",
            intensity=0.4, duration_hint_s=1.0,
            announce_text=text,
            announce_voice=voice,
            announce_engine=announce_engine,
        ))

    def _maybe_prepend_person_greeting(self, text: str) -> str:
        """M19 — return ``text`` with a person-present greeting variant prepended
        iff a person is visible in the most-recent camera frame; else ``text``
        unchanged. Best-effort + time-bounded; NEVER raises into the wake path.

        Runs the (cheap) frame read + decode + person-detector on a short-lived
        worker thread and waits at most the configured budget
        (``REACHY_WAKE_PERSON_GREETING_BUDGET_S``). If the detection overruns
        the budget, errors, or finds no person / no recent frame, ``text`` is
        returned unchanged — the wake greeting is never delayed beyond the
        budget and never blocked.
        """
        try:
            present = self._person_present_on_wake()
        except Exception:  # noqa: BLE001 — greeting must never break the wake path
            log.debug("M19: person-present check raised (non-fatal)",
                      exc_info=True)
            return text
        if not present:
            return text
        greeting = _next_person_greeting()
        log.info("M19: person detected on wake — prepending %r", greeting)
        # Keep the persona's own line intact, just lead with the variant.
        return f"{greeting} {text}" if text else greeting

    def _person_present_on_wake(self) -> bool:
        """True iff a person is visible in the latest RECENT camera frame.

        Time-bounded: the frame grab + decode + detector run on a daemon worker
        thread and we wait at most ``_wake_person_budget_s()``; an overrun (or
        any error inside) returns False so the wake greeting falls back to the
        plain line. Detector + frame reader + clock are injectable (the
        ``_wake_*`` attrs set in ``__init__``) so this runs offline in tests.
        """
        detector = self._wake_person_detector or _get_guard_detector()
        result: dict[str, bool] = {"present": False}

        def _work() -> None:
            try:
                frame = _read_recent_camera_frame(
                    frame_reader=self._wake_frame_reader,
                    clock=self._wake_clock,
                    mtime_reader=self._wake_frame_mtime,
                )
                if frame is None:
                    return
                # deep_scan=True forces the precise YOLO "person" pass even on a
                # frame the Haar fast pass misses; the guard detector degrades to
                # Haar-only (face/body -> person) when YOLO is unavailable.
                detections = detector.detect(frame, deep_scan=True)
                result["present"] = _detections_have_person(detections)
            except Exception:  # noqa: BLE001 — worker must never escape
                log.debug("M19: person-detect worker raised (non-fatal)",
                          exc_info=True)

        worker = threading.Thread(
            target=_work, name="guardian-wake-person-detect", daemon=True)
        worker.start()
        worker.join(timeout=_wake_person_budget_s())
        if worker.is_alive():
            # Overran the budget — abandon it (daemon, so it can't outlive the
            # process) and proceed with the plain greeting. The wake is never
            # delayed beyond the budget.
            log.debug("M19: person-detect exceeded budget — plain greeting")
            return False
        return result["present"]

    def _activate_persona_for_wake(self, model_name: str) -> None:
        """Switch the live persona to the one mapped to ``model_name``.

        Each armed wake-word maps 1:1 to a persona (``personas.WAKE_TO_PERSONA``).
        On wake we make that persona current so (a) the self-announce greeting +
        voice come from the right character and (b) the conv session that starts
        next inherits the right attitude/voice. No-op when the wake-word has no
        persona mapping or the persona is already current (avoids a redundant
        file write + wake-cache re-synth). Best-effort: never raises into the
        wake path.
        """
        p = persona_for_wake(model_name)
        if p is None:
            return
        try:
            if current_persona().id != p.id:
                set_current_persona(p.name)
                log.info("wake switched persona -> %s (wake=%s)", p.name, model_name)
        except Exception:
            log.exception("could not switch persona on wake (model=%s)", model_name)

    def _enqueue_look_ahead(self) -> None:
        """Leave Sleep into the SDK home posture: upright, looking ahead."""
        log.info("enqueue look-ahead upright (exit sleep)")
        self.queue.enqueue(MotionDesire(
            source="reaction",
            intent="calm",
            prosody="calm",
            intensity=0.2,
            duration_hint_s=2.0,
            interruptible=True,
            primitives=["stand_up_straight"],
        ))

    def _enqueue_wake_ack_flick(self) -> None:
        """M55.1: tiny gesture-only desire that fires within ~100ms of wake-word
        detection. Visual debug signal that the listener actually heard. Distinct
        from the full greet (M55.2) which speaks + does a larger emotion.

        Pinned to ``attentive1`` — small, quick, antenna-leading primitive from
        the live emotion library (also the canonical pick in
        ``primitives.py`` for ``("alert", "serious")``). No dedicated
        antenna primitive exists today; adding one is M4-registry work and
        is out of scope for this commit.
        """
        log.debug("enqueue wake-ack flick (M55.1 pre-greet visual ack)")
        self.queue.enqueue(MotionDesire(
            source="reaction",
            intent="alert",
            prosody="energetic",
            intensity=0.4,
            duration_hint_s=0.5,
            interruptible=True,
            primitives=["attentive1"],
        ))

    # ---- M74: capability announcement + 'help' action-wakeword ----------

    def _capability_announcement(self) -> str:
        """The spoken "here's what you can say" line, built from the armed
        wake-word set. Pure text; never raises into a wake/boot path."""
        try:
            return build_capability_announcement(self.wake_models)
        except Exception:
            log.exception("building capability announcement failed; using stub")
            return "Reachy online. Say okay nabu to wake me."

    def _enqueue_announce_desire(self, text: str, *, reason: str,
                                 with_primitive: bool = True) -> None:
        """Enqueue a spoken system-capability announcement (gesture + TTS).

        Phase 2 policy (``tts.announce_policy``): boot, help wake-word, and
        guard enter/exit always use the **default persona** voice/gesture —
        Reachy-as-system — never the currently selected character.

        Distinct from ``_enqueue_greet_desire`` (persona self-announce on wake
        in *current* persona voice).

        M86: ``with_primitive=False`` makes the desire TTS-ONLY (no body
        primitive). Guard-mode announcements use this so the subconscious speaks
        but does NOT move motors while the patrol thread is the motor driver.
        """
        try:
            from ..tts.announce_policy import (
                system_capability_announce_voice,
                system_capability_wake_gesture,
            )
            voice = system_capability_announce_voice()
            gesture = system_capability_wake_gesture()
        except Exception:
            log.exception("system capability voice lookup failed; announcing bare")
            voice = None
            gesture = None
        log.info("enqueue announce desire (reason=%s, %d chars, primitive=%s)",
                 reason, len(text), with_primitive)
        kwargs = dict(
            source="reaction", intent="greet", prosody="warm",
            intensity=0.5, duration_hint_s=2.0,
            announce_text=text, announce_voice=voice,
        )
        if gesture and with_primitive:
            kwargs["primitives"] = [gesture]
        self.queue.enqueue(MotionDesire(**kwargs))

    def _handle_help_wake(self, model_name: str) -> None:
        """M74 — the 'help' action-wakeword: animate + announce capabilities
        WITHOUT switching persona or starting a conversation.

        From SLEEPING it wakes just enough to speak (energise + go IDLE) but
        deliberately does NOT call ``conscious.start()`` (no conversation).
        Wake-word is Sleep-only: leaving Sleep disarms the listener (operator
        returns via Sleep or WebUI). From IDLE it just animates + announces.
        Mid-interaction states are ignored.
        """
        with self._lifecycle_lock:
            cur = self.state.current
            if cur in (State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED):
                log.info("help wake ignored mid-interaction (state=%s)", cur.value)
                return
            if cur == State.SLEEPING and self._sleep_locked():
                self._note_sleep_lock_block(f"help wake ({model_name})")
                return
            if cur == State.SLEEPING:
                log.info("help wake from SLEEPING: waking to announce (no conv)")
                if not self.state.transition(State.IDLE, reason=f"help:{model_name}"):
                    return
                self._spawn_subconscious()
                # Restore volume: we woke from SLEEPING (the fade may have muted
                # us) and are about to SPEAK the capability announce — make it
                # audible. Best-effort; cancels any in-flight fade.
                self._restore_volume_on_wake()
                # Left Sleep → wake-word off until next sleep. Re-publish so
                # wake_word_armed=False (transition publish ran while armed).
                self._disarm_wake_word()
                self._publish_state()
            self._enqueue_wake_ack_flick()
            self._enqueue_announce_desire(
                self._capability_announcement(), reason=f"help:{model_name}",
            )
        try:
            self.touch_activity()
        except Exception:
            log.exception("touch_activity failed in help wake")


    # ---- internals -------------------------------------------------------

    # ---- issue #54 motor-state helpers -------------------------------------

    def _statue_rest_eligible(self) -> bool:
        """Subconscious predicate: genuinely waiting in Statue (may rest)."""
        try:
            return bool(
                self._statue
                and self.state.current == State.IDLE
                and not self._guard_mode_active
                and not self._look_at_busy
                and not self._motor_estop.is_set()
                and not self._chat_active()
            )
        except Exception:
            return False

    def _ensure_motors_energized(self, reason: str, *,
                                 timeout_s: float = 0.0) -> bool:
        """Re-energise out of a Statue/idle rest before a guardian writer moves.

        Never under e-stop. Non-blocking by default; ``timeout_s`` > 0 waits
        (bounded) for the subconscious to report torque on. Returns True when
        the motors are live (or, non-blocking, when the request was sent).
        """
        if self._motor_estop.is_set():
            return False
        svc = self._subconscious
        if svc is None:
            return False
        if getattr(svc, "motors_resting", None) is not True:
            return True
        log.info("energise from rest (%s)", reason)
        try:
            svc.request_energize()
        except Exception:
            log.debug("request_energize failed", exc_info=True)
            return False
        if timeout_s <= 0:
            return True
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not self._stop.is_set():
            if getattr(svc, "motors_resting", None) is not True:
                return True
            if self._motor_estop.is_set():
                return False
            time.sleep(0.05)
        return getattr(svc, "motors_resting", None) is not True

    def _ensure_torque_off(self, reason: str, *, animate: bool = True,
                           rested: bool = False) -> None:
        """Disable torque on the shared handle and publish rest (best effort).

        ``animate`` runs ``goto_sleep`` first unless e-stopped or a (wedged)
        guard patrol thread is still alive — never fight a live writer.
        Rest is published only when we disabled here or the caller knows the
        motors already rested (``rested``) — never a guess.
        """
        reachy = self._reachy
        disabled = False
        if reachy is not None:
            patrol_alive = (self._guard_thread is not None
                            and self._guard_thread.is_alive())
            if animate and not self._motor_estop.is_set() and not patrol_alive:
                try:
                    reachy.goto_sleep()
                except Exception:
                    log.debug("%s: goto_sleep failed", reason, exc_info=True)
            for ids in (None, ["left_antenna", "right_antenna"]):
                try:
                    if ids is None:
                        reachy.disable_motors()
                        disabled = True
                    else:
                        reachy.disable_motors(ids=ids)
                except Exception:
                    log.debug("%s: disable_motors(%s) failed", reason, ids,
                              exc_info=True)
        if not (disabled or rested):
            log.warning("%s: could not confirm torque-off (no shared handle)",
                        reason)
            return
        try:
            from ..subconscious import motor_state
            motor_state.write_motors_resting()
        except Exception:
            log.debug("%s: write_motors_resting failed", reason, exc_info=True)


    def _on_stop_event(self, model_name: str, score: float) -> None:
        """Non-LLM stop path (#302/#421): the stop-word ends the active turn.

        The local pipeline runs in the conversation process, so the orchestrator
        ends the turn via the existing ``terminate_conv`` path (gentle, keeps the
        robot awake). No transcript keyword matching.
        """
        log.info("STOP event: model=%s score=%.2f state=%s",
                 model_name, score, self.state.current.value)
        try:
            self.terminate_conv(reason="stop-word")
        except Exception:
            log.exception("stop-word terminate_conv failed")

    def _on_wake_event(self, model_name: str, score: float, *, simulated: bool = False) -> None:
        """Called by the wake-word listener thread on detection."""
        # Issue #85 — per-word gate (hey_mycroft needs the realtime arm).
        # Drop before the ledger / idle reset / motors so a false trigger
        # cannot leave Statue rest or queue an idle animation.
        if not wake_gating.accept_wake(model_name):
            log.info("WAKE ignored: %s score=%.2f (requires armed realtime test)",
                     model_name, score)
            return
        log.info("WAKE event: model=%s score=%.2f state=%s",
                 model_name, score, self.state.current.value)
        # M50.3.1 — append one row to the persistent wake-event ledger so the
        # WebUI activations timeline shows real wake fires (model + score).
        # Best-effort; the writer never raises, the guard is belt-and-braces.
        try:
            live_contracts.append_wake_event(
                model=model_name, score=score, state=self.state.current.value,
            )
        except Exception:
            log.debug("wake-event history append failed (non-fatal)", exc_info=True)
        if not simulated:
            mode_history.wake("wake_word", model=model_name, score=score)
        # Sleep lock (docs/SLEEP_LOCK.md): logged + ledgered above, but a
        # wake-word never leaves a locked Sleep (no persona switch, no ack
        # flick, no sensitivity reset).
        if self._sleep_locked():
            self._note_sleep_lock_block(
                f"wake-word {model_name} (score={score:.2f})")
            # Issue #62 — a locked Reachy can still be released by voice:
            # hold the next few seconds in memory and listen for "unlock
            # sleep" / "wake up for real".
            self._begin_voice_release(model_name)
            return
        # Issue #54 — the listener is disarmed while e-stopped; a detection
        # racing that disarm must not wake (or re-energise) anything either.
        if self._motor_estop.is_set():
            log.warning("wake-word %s ignored: e-stop latched "
                        "(send enable_motors)", model_name)
            return
        # M89 — a wake was ACCEPTED (it already cleared the lockout + raised
        # threshold inside the listener), so disengage the sleep→wake curve
        # immediately. This is the genuine-wake clear: it stops the curve from
        # suppressing the session we're starting and resets it for the next
        # sleep. wake() below also clears (idempotent); doing it here too covers
        # the IDLE re-summon edge that doesn't call wake().
        self._clear_sleep_sensitivity()
        # Idle mode: a genuine wake re-engages the robot, so leave idle mode —
        # a full fresh idle window must elapse before it animates/sleeps again.
        self._idle.reset()
        # Classify the wake (M64 precedence: the 'help'/'guard' ACTION words —
        # which animate/announce or toggle the patrol without switching persona
        # or starting a conversation — first, else the mode map). The decision
        # lives in WakeRouter; we dispatch to the matching handler here. The
        # handler bodies stay on the guardian (they need deep state). A wake is
        # never lost: an unknown route falls through to the expressive-chat path.
        route = self._wake_router.route(model_name)
        # Issue #71: an ARMED OpenAI Realtime test overrides this word's mode
        # (hey_mycroft is mapped 'idle') for one wake, so the next wake opens
        # the guarded chat. The arm itself is consumed by the conv cost gate.
        if route not in (ROUTE_HELP, ROUTE_GUARD):
            try:
                from ..conversation import realtime_guard as _rt_guard
                if _rt_guard.wants_realtime_chat(model_name):
                    log.warning("wake %s: realtime test ARMED; routing to the "
                                "guarded OpenAI Realtime chat (mode %r overridden)",
                                model_name, route)
                    route = None
            except Exception:
                log.debug("realtime guard wake check failed", exc_info=True)
        if route == ROUTE_HELP:
            self._handle_help_wake(model_name)
        elif route == ROUTE_GUARD:
            self._handle_guard_wake(model_name)
        elif route == ROUTE_HA_ASSIST:
            self._handle_ha_assist_wake(model_name, score)
        elif route == ROUTE_IDLE:
            self._handle_idle_wake(model_name, score)
        else:
            self._handle_expressive_chat_wake(model_name, score)

    def _handle_ha_assist_wake(self, model_name: str, score: float) -> None:
        """M64 STUB — the exact landing site for M65 (Home-Assistant assist).

        M65 is NOT built: until it lands, a wake-word routed to ``ha_assist``
        WARNs (pinned by test) and falls back to the expressive-chat path so
        the wake is never swallowed. M65 replaces this body with the real HA
        assist-pipeline session; the signature and the call site in
        ``_on_wake_event`` are stable.
        """
        log.warning("wake model %r routed to mode 'ha_assist' but M65 is "
                    "not built — falling back to expressive_chat",
                    model_name)
        self._handle_expressive_chat_wake(model_name, score)

    def _handle_expressive_chat_wake(self, model_name: str,
                                     score: float) -> None:
        """Persona-chat wake path (mode ``expressive_chat``) — Active only.

        Conversation is restricted to Active mode. Guard owns the robot when
        engaged: a chat wake-word must NOT restart the conv loop (live repro
        2026-07-12: hey_luna during Guard re-started chat while patrol ran).
        Sleeping → wake into Active + chat is fine. ``score`` kept for handler
        signature parity with ha_assist.
        """
        # Hard gate: no conversation while Guard is engaged.
        if self._guard_mode_active:
            log.info(
                "expressive chat wake ignored — guard mode engaged "
                "(model=%s); conversation is Active-only",
                model_name,
            )
            return
        # 2026-05-29 — whichever wake-word fired selects its persona FIRST, so
        # the greeting text + voice + the about-to-start conv session all match
        # the character the user summoned. Must run before the re-synth (so the
        # cache rebuilds against the new voice) and before any greet enqueue.
        # M73: take ONE state snapshot for the whole dispatch decision. The
        # prior code read self.state.current twice (cur_state then cur) with a
        # re-synth in between, so the state could shift mid-handler. wake() below
        # re-validates SLEEPING under the lifecycle lock, so basing the branch on
        # this single snapshot is safe even if the state changes after we read.
        state0 = self.state.current
        if state0 in (State.SLEEPING, State.IDLE):
            self._activate_persona_for_wake(model_name)
        # M55.2 — lazy persona-change re-synth. Cheap when the persona
        # hasn't moved; spawns a background rebuild when it has. We do
        # this BEFORE enqueuing the greet desire so the motion executor
        # sees an up-to-date `_last_prebuilt_voice` stamp.
        try:
            self.maybe_resynth_wake_cache()
        except Exception:
            log.debug("maybe_resynth_wake_cache raised (non-fatal)", exc_info=True)
        if state0 in (State.SLEEPING, State.IDLE):
            # M55.1: instant antenna-flick BEFORE the full greet — visual debug
            # ack that detection fired (the user sees motion within ~100 ms even
            # if the full wake path takes longer to synth the spoken greeting).
            self._enqueue_wake_ack_flick()
        if state0 == State.SLEEPING:
            self.wake(reason=f"wakeword:{model_name}", start_conversation=True)
        elif state0 == State.IDLE:
            # User is summoning while already awake-but-not-listening (Active).
            # Re-greet + start conversation. Guard is already rejected above.
            log.info("re-greet from IDLE (wake=%s) — Active conversation", model_name)
            # Issue #54 — do NOT route through wake(): its already-awake branch
            # ran its own flick + _start_conversation, and this branch then
            # greeted + started the conversation AGAIN (double flick, double
            # chat-volume threads). Just make sure torque is up (Statue rest).
            self._ensure_motors_energized(f"wakeword-idle:{model_name}")
            # Volume: a genuine wake-word fired while already awake (e.g. the
            # user had used the conv ``silence`` tool to mute). Restore to full
            # BEFORE the greet enqueue so the acknowledgement is audible — this
            # is the "volume returns on the next wake-word" the silence tool
            # advertises. Best-effort; cancels any in-flight fade too.
            try:
                self._restore_volume_on_wake(force=True)
            except TypeError:
                self._restore_volume_on_wake()
            self._enqueue_greet_desire(reason=f"wakeword-idle:{model_name}")
            self._start_conversation(reason=f"wakeword-idle:{model_name}")
            try:
                self.note_engagement("wake_word")
            except Exception:
                log.exception("note_engagement failed in IDLE wake branch")
        # else: in LISTENING/THINKING/SPEAKING/MUTED — user is mid-interaction.
        # Don't interrupt; just log. Future M11 work can decide policy.

    def _handle_idle_wake(self, model_name: str, score: float) -> None:
        """Idle-only wake: energise / animate / listen, no conversation, no HF.

        Used for every configured wake-word except okay_nabu (and close
        nabu aliases). Does not start conv_manager / conscious, does not
        enable antenna-noise, and does not touch the /listening master
        switch. ``score`` kept for handler signature parity.
        """
        if self._guard_mode_active:
            log.info(
                "idle wake ignored — guard mode engaged (model=%s)",
                model_name,
            )
            return
        state0 = self.state.current
        if state0 in (State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED):
            log.info("idle wake ignored mid-interaction (state=%s model=%s)",
                     state0.value, model_name)
            return
        log.info("idle wake (no conversation) model=%s score=%.2f state=%s",
                 model_name, score, state0.value)
        if state0 == State.SLEEPING:
            self.wake(reason=f"wakeword-idle-only:{model_name}",
                      start_conversation=False)
        elif state0 == State.IDLE:
            try:
                self._enqueue_wake_ack_flick()
            except Exception:
                log.debug("idle-wake ack flick failed (non-fatal)", exc_info=True)
            try:
                self._play_idle_animation()
            except Exception:
                log.debug("idle-wake animation failed (non-fatal)", exc_info=True)
        try:
            self.note_engagement("wake_word")
        except Exception:
            log.exception("note_engagement failed in idle wake")

    @classmethod
    def live_guardian(cls):
        return live_guardian()

    @classmethod
    def _register_live(cls, g) -> None:
        _register_live(g)

    @classmethod
    def _unregister_live(cls, g) -> None:
        _unregister_live(g)


    def _active_idle(self) -> bool:
        """True iff awake-but-idle and so eligible to self-engage: state IDLE,
        not guarding, not already mid-conversation."""
        return (self.state.current == State.IDLE
                and not self._guard_mode_active
                and not self._chat_active())

    def _active_actions(self) -> ActiveModeActions:
        """The side effects the ActiveModeController drives."""
        return ActiveModeActions(
            chime=self._active_play_chime,
            start_conversation=self._active_start_conversation,
            start_detection=lambda: None,   # frames grabbed on demand per tick
            stop_detection=lambda: None,
            terminate_conversation=lambda: self.terminate_conv(
                reason="active-mode-spurious"),
            play_dance=self._active_play_dance,
        )

    def _active_play_chime(self) -> None:
        """Play the short 'entering active mode' chime (off-thread, best-effort)."""
        try:
            from ..behaviours import boot_chime
            threading.Thread(target=boot_chime.play,
                             name="active-mode-chime", daemon=True).start()
        except Exception:
            log.debug("active-mode chime failed (non-fatal)", exc_info=True)

    def _active_start_conversation(self) -> None:
        """Self-initiate a conversation with NO wake word — the simulate_wake
        path (score=1.0), so the full conversation machinery starts exactly as a
        mic detection would."""
        try:
            model = self.wake_models[0] if self.wake_models else DEFAULT_WAKE
            log.info("active-mode: starting conversation via synthetic wake (%s)",
                     model)
            self._on_wake_event(model, score=1.0)
        except Exception:
            log.exception("active-mode start_conversation failed")

    def _active_play_dance(self) -> None:
        """Play a dance animation when person detected in active mode (toggled
        by config, default on). Uses amused/energetic to pick a dance primitive."""
        try:
            self.queue.enqueue(MotionDesire(
                source="reaction",
                intent="amused",
                prosody="energetic",
                intensity=0.6,
                duration_hint_s=5.0,
            ))
            log.info("active-mode: dance on person detection")
        except Exception:
            log.debug("active-mode play_dance failed (non-fatal)", exc_info=True)


    def _try_post_active_slack(self, jpeg: bytes, *, labels: list, desc: str) -> None:
        """Active-mode detections do not post camera images to Slack.

        Camera frames go to Slack only for guard-mode intruder detections
        (issue #99). Kept as a no-op so the active-mode caller stays
        unchanged; ``post_detections`` outside guard mode posts nothing
        visual.
        """
        return

    def _read_noise_class(self) -> "str | None":
        """The live ambient-noise band ('silent'..'very_loud'), or None if the
        publisher snapshot is missing/garbled (active mode then just waits)."""
        try:
            from ..audio import ambient_noise
            from ..behaviours import active_mode
            d = json.loads(ambient_noise.ambient_noise_file().read_text())
            c = d.get("classification")
            return c if c in active_mode.NOISE_LEVELS else None
        except Exception:
            return None

    def _chat_active(self) -> bool:
        """True iff a conversation is in progress (M76).

        Delegates to the conscious hook so the signal works for whatever
        backs conv today (systemd unit) or tomorrow (in-process, M62), and
        stays False under the no-op / containment hook. Never raises — a
        failed probe is treated as "no chat" so it can't pin the robot awake.
        """
        try:
            return bool(self.conscious.is_active())
        except Exception:
            log.exception("conscious.is_active() raised; treating as inactive")
            return False

    def _conversation_allowed(self) -> bool:
        """Conversation is legal only in Active mode: awake, not guarding.

        Operating Mode pads: Sleep / Guard / Puppet must not run chat.
        Active == guardian awake (IDLE/LISTENING/…) without guard engaged.
        """
        if self._guard_mode_active:
            return False
        if self.state.current == State.SLEEPING:
            return False
        return True

    def _restart_conversation(self, *, reason: str = "") -> None:
        """Stop the current local chat and start a fresh session in-place.

        Used by the OpenAI Realtime handoff: the robot is already awake and
        talking; we must not sleep or wait for a second wake word.
        """
        self._stop_conversation(reason=f"restart:{reason}")
        self._start_conversation(reason=f"restart:{reason}")

    def _start_conversation(self, *, reason: str = "") -> None:
        """Start the conv loop only when Active-mode policy allows it."""
        if not self._conversation_allowed():
            log.info(
                "conversation start blocked (reason=%s guard=%s state=%s) "
                "— chat is Active-only",
                reason, self._guard_mode_active,
                getattr(self.state.current, "value", self.state.current),
            )
            return
        # A chat (wave / wake-word / WebUI / active mode) always leaves Statue.
        self._leave_statue(reason or "conversation")
        self._anim_handoff_clear()
        # Every chat entry: speaker to 100% so greeting + replies are audible.
        self._chat_volume_up(reason)
        # Talk loop owns the mic: force /listening off so wake-word cannot
        # overlap HF/VAD. Previous flag is restored in _stop_conversation.
        try:
            from ..behaviours import listening
            listening.suspend_for_conversation()
        except Exception:
            log.exception("listening suspend for conversation failed (reason=%s)",
                          reason)
        self._begin_wake_preroll(reason)
        try:
            self.conscious.start()
            self._record_mode(mode_history.trigger(reason, default="chat_start"))
        except Exception:
            self._record_mode("chat_start")
            log.exception("conscious.start failed (reason=%s)", reason)
            try:
                from ..behaviours import listening
                listening.restore_after_conversation()
            except Exception:
                log.debug("listening restore after failed start (reason=%s)",
                          reason, exc_info=True)

    def _begin_wake_preroll(self, reason: str) -> None:
        """#200: buffer the wake-word mic from now until Pipecat is live, so
        words said while the chat starts up reach the conversation."""
        try:
            if self.conscious.is_active():
                return  # chat already live: its mic is already flowing
            from ..conversation import wake_preroll
            wake_preroll.begin(getattr(self, "_listener", None), reason=reason)
        except Exception:
            log.warning("wake pre-roll start failed (reason=%s); speech before "
                        "the conversation is live will be lost", reason,
                        exc_info=True)

    def _enforce_conversation_active_only(self) -> None:
        """Belt-and-braces: kill chat if it is running outside Active.

        Covers races (wake-word restarting chat mid-guard enter, stuck
        heartbeat after stop, etc.). Cheap; safe to call from the poll loop.
        """
        if self._conversation_allowed():
            return
        if not self._chat_active():
            # Still clear a stale heartbeat so disarm logic doesn't thrash.
            try:
                age = conversation_activity_age_s()
            except Exception:
                age = None
            if age is not None and age < 600:
                try:
                    from ..conscious.conv_activity import clear_conversation_activity
                    clear_conversation_activity()
                except Exception:
                    pass
            return
        log.warning(
            "conversation running outside Active (guard=%s state=%s) — stopping",
            self._guard_mode_active,
            getattr(self.state.current, "value", self.state.current),
        )
        self._stop_conversation(reason="enforce_active_only")
        try:
            self._arm_wake_word()
        except Exception:
            pass

    # ---- helpers ---------------------------------------------------------

    def last_user_event_age(self) -> float:
        """Seconds since last activity-file mtime; +inf if file missing."""
        if not ACTIVITY_FILE.exists():
            return float("inf")
        return time.time() - ACTIVITY_FILE.stat().st_mtime

    @staticmethod
    def touch_activity() -> None:
        """Conscious will call this each turn. We expose it as a static so the
        WebUI/POST endpoints can do it during testing."""
        ACTIVITY_FILE.parent.mkdir(parents=True, exist_ok=True)
        ACTIVITY_FILE.touch()

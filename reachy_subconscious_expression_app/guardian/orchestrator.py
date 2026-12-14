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
import math
import os
import signal
import subprocess
import threading
from contextlib import contextmanager
import time
import weakref
from pathlib import Path
from typing import Any, Callable

from ..behaviours import idle_mode
from .active_controller import ActiveModeActions, ActiveModeController
from .idle_controller import IdleActions, IdleController
from .wave_controller import INELIGIBLE, WaveActions, WaveToChatController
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
    default_persona,
    on_persona_changed,
    persona_for_wake,
    set_current_persona,
)
from ..core.queue import DesiresQueue
from ..core.schema import MotionDesire
from ..subconscious.service import SubconsciousService
from ..subconscious.state_machine import State, StateMachine
from ..tts import wake_cache as _wake_cache
from ..audio.volume import VolumeController
from ..audio.sleep_amp import SleepAmp
from ..behaviours import antenna_indicator, estop_latch, sleep_lock, timed_sleep
from ..core import daemon_motors
from ..wakewords import armed_set as wake_armed_set
from ..wakewords import gating as wake_gating
from ..wakewords import registry as wakeword_registry
from ..wakewords.listener import WakeWordListener
from . import noise_wake as _noise_wake
from . import voice_release as _voice_release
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


class Guardian:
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

    # ---- sleep lock (docs/SLEEP_LOCK.md) ------------------------------------

    def _sleep_locked(self) -> bool:
        """True iff SLEEPING and the persistent sleep lock is in force.

        While locked only a deliberate wake (``wake`` verb / WebUI Wake /
        ``POST /wake``, WebUI enter-guard, forced ``simulate_wake``, or
        ``sleep_unlock``) may leave Sleep; wake-words, waves and in-process
        schedulers are logged and ignored. Best-effort: any error reads as
        unlocked so a filesystem hiccup can never wedge a wake.
        """
        try:
            return (self.state.current == State.SLEEPING
                    and sleep_lock.is_locked())
        except Exception:
            log.debug("sleep-lock probe failed (non-fatal)", exc_info=True)
            return False

    def _note_sleep_lock_block(self, trigger: str, *,
                               throttle_s: float = 0.0) -> None:
        """Log one 'ignored while sleep-locked' line (optionally throttled
        per trigger so the 1 s reconcile paths stay quiet)."""
        now = time.monotonic()
        key = trigger.split(" ", 1)[0]
        last = self._sleep_lock_notes.get(key)
        if throttle_s > 0 and last is not None and now - last < throttle_s:
            return
        self._sleep_lock_notes[key] = now
        log.info("sleep lock: ignoring %s — staying asleep (deliberate wake "
                 "required: WebUI Wake / POST /wake / sleep_unlock verb)",
                 trigger)

    def _set_sleep_lock(self, reason: str) -> None:
        """Set the lock for a sleep with ``reason`` when knob + scope allow."""
        try:
            if sleep_lock.should_lock_for(reason):
                sleep_lock.lock(reason=reason)
        except Exception:
            log.debug("sleep-lock set failed (non-fatal)", exc_info=True)

    def _clear_sleep_lock(self, reason: str) -> bool:
        """Deliberate wake / unlock: clear the lock. Returns True iff a lock
        was removed (callers republish state + re-arm when still asleep)."""
        try:
            regular = sleep_lock.unlock(reason=reason)
            timed = timed_sleep.clear()
            return bool(regular or timed)
        except Exception:
            log.debug("sleep-lock clear failed (non-fatal)", exc_info=True)
            return False

    def _sleep_unlock(self, reason: str = "request") -> None:
        """``sleep_unlock`` verb: clear the lock but STAY asleep, so the
        wake-word (and other triggers) work again. Re-arms the detectors if
        the pause-listener knob had paused them."""
        with self._lifecycle_lock:
            try:
                from ..audio import night_volume
                night_volume.note_held_wake_if_night()
            except Exception:
                log.debug("note_held_wake on sleep_unlock failed",
                          exc_info=True)
            removed = self._clear_sleep_lock(f"sleep_unlock:{reason}")
            log.info("sleep_unlock verb: lock %s; state=%s (staying put)",
                     "cleared" if removed else "was not set",
                     self.state.current.value)
            if self.state.current == State.SLEEPING:
                self._arm_wake_word()
            self._publish_state()

    def _reconcile_scheduled_sleep_lock(self) -> None:
        """``scheduled`` scope: release the lock once the quiet window ends.

        The lock is presence-based and set by a sleep INSIDE the schedule
        window, so without this a night sleep would stay deaf all morning —
        the same trap issue #59 fought (and the "deaf for weeks" live bug).
        No-op unless locked, and never releases an ``all`` / ``explicit``
        scope lock (those are deliberate and only a wake/unlock clears them).
        Cheap: an env read + a stat per tick. Best-effort; never raises into
        the supervisor loop.
        """
        if self._stop.is_set() or not sleep_lock.is_regular_locked():
            return
        with self._lifecycle_lock:
            if (sleep_lock.scope() != sleep_lock.SCOPE_SCHEDULED
                    or sleep_lock.scheduler_locks()
                    or not sleep_lock.unlock("schedule:window-ended")):
                return
            if self.state.current == State.SLEEPING:
                self._arm_wake_word()
                self._publish_state()

    def _preserve_quiet_sleep_lock(self) -> bool:
        """Apply the quiet lock before releasing a timed lease in its window."""
        from ..audio import night_volume
        return (self.state.current != State.SLEEPING
                or sleep_lock.is_regular_locked()
                or sleep_lock.scope() != sleep_lock.SCOPE_SCHEDULED
                or not night_volume.should_sleep_locked_now()
                or sleep_lock.lock("schedule:timed-sleep-expired"))

    def _reconcile_timed_sleep(self) -> None:
        if self._stop.is_set() or not sleep_lock.enabled() or not timed_sleep.is_armed():
            return
        with self._lifecycle_lock:
            if timed_sleep.reconcile(self._preserve_quiet_sleep_lock):
                if self.state.current == State.SLEEPING:
                    self._arm_wake_word()
                self._publish_state()

    def _sleep_for(self, seconds: int) -> bool:
        with self._lifecycle_lock:
            if not sleep_lock.enabled() or not timed_sleep.arm(seconds):
                return False
            # Persist before teardown so a crash during sleep still boots safe.
            # Drop the timer on a handled failure that leaves the guardian awake.
            try:
                if not self.sleep(reason="request:timed", lock=False):
                    return False
                self._arm_wake_word()
                self._publish_state()
                return True
            finally:
                if self.state.current != State.SLEEPING:
                    timed_sleep.clear()

    def _idle_sleep_s(self) -> float:
        """Idle seconds before auto-Sleep: the voice-settable user setting
        (issue #65) wins over the constructor / env default."""
        try:
            from ..core import user_settings
            v = user_settings.get("idle_sleep_s")
            if v is not None:
                return float(v)
        except Exception:
            log.debug("idle_sleep_s user setting read failed", exc_info=True)
        return float(self.t_idle_sleep_s)

    @property
    def wake_origin(self) -> str | None:
        return self._wake_origin

    def _record_wake_origin(self, reason: str, *,
                            deliberate: bool = False) -> None:
        """Stamp how we left SLEEPING and start the return-to-sleep clock."""
        self._wake_origin = classify_wake_origin(reason, deliberate=deliberate)
        self._wake_return_upgraded = False
        self._last_person_seen_mono = None
        self._vision_watch_start = None
        self._vision_tick_mono = None
        try:
            self.touch_activity()
        except Exception:
            log.debug("touch_activity on wake origin failed", exc_info=True)

    def _noise_wake_return_s(self) -> float:
        try:
            from ..core import user_settings
            v = user_settings.get("noise_wake_return_s")
            if v is not None:
                return float(v)
        except Exception:
            log.debug("noise_wake_return_s user setting read failed",
                      exc_info=True)
        return float(DEFAULT_NOISE_WAKE_RETURN_S)

    def _return_to_sleep_s(self) -> float:
        """Seconds of no real engagement before a silent return-to-sleep."""
        if (self._wake_origin == WAKE_ORIGIN_NOISE
                and not self._wake_return_upgraded):
            return self._noise_wake_return_s()
        return self._idle_sleep_s()

    def _no_person_aggressive_s(self) -> float:
        try:
            from ..core import user_settings
            v = user_settings.get("no_person_aggressive_s")
            if v is not None:
                return float(v)
        except Exception:
            log.debug("no_person_aggressive_s user setting read failed",
                      exc_info=True)
        return float(DEFAULT_NOISE_PERSON_AGGRESSIVE_S)

    @property
    def last_person_seen(self) -> float | None:
        """Monotonic timestamp of the last face/person, or None."""
        return self._last_person_seen_mono

    def note_person(self, seen: bool, *, vision_ok: bool = True,
                    now: float | None = None) -> None:
        """Record a vision tick: person present/absent, or camera/estimator fail."""
        now = time.monotonic() if now is None else float(now)
        self._vision_tick_mono = now
        if not vision_ok:
            self._vision_ok = False
            if not self._vision_error_logged:
                self._vision_error_logged = True
                log.info("no-person: vision unavailable — keeping origin-based timer")
            return
        self._vision_ok = True
        self._vision_error_logged = False
        if self._vision_watch_start is None:
            self._vision_watch_start = now
        if seen:
            self._last_person_seen_mono = now

    def _vision_fresh(self, now: float | None = None) -> bool:
        """True only if a camera/pose tick landed within VISION_STALE_S."""
        if not getattr(self, "_vision_ok", False):
            return False
        tick = getattr(self, "_vision_tick_mono", None)
        if tick is None:
            return False
        now = time.monotonic() if now is None else float(now)
        return (now - tick) <= float(self.VISION_STALE_S)

    def person_absent_s(self, now: float | None = None) -> float | None:
        """Seconds since the last person, or since watch start if never seen.

        None when vision is unavailable/errored, stale, or has never produced a tick.
        """
        now = time.monotonic() if now is None else float(now)
        if not self._vision_fresh(now):
            return None
        if self._last_person_seen_mono is not None:
            return max(0.0, now - self._last_person_seen_mono)
        if self._vision_watch_start is not None:
            return max(0.0, now - self._vision_watch_start)
        return None

    def _reply_in_flight(self) -> bool:
        """TTS/playback or a CPU-budgeted turn — not merely LISTENING."""
        try:
            from ..core import barge_signal
            if barge_signal.reply_playback_active():
                return True
            if barge_signal.own_speech_playing():
                return True
        except Exception:
            pass
        try:
            from ..core import cpu_budget
            if cpu_budget.busy():
                return True
        except Exception:
            pass
        return False

    def _turn_blocks_sleep(self) -> bool:
        """Block sleep only while a reply or turn is actually in flight.

        An abandoned wake-word chat (thread alive, nobody talking) must still
        time out on the idle clock. A fresh conversation heartbeat is the
        post-chat grace so we do not sleep the instant a turn ends.
        """
        if self._reply_in_flight():
            return True
        try:
            from ..conscious.conv_activity import conversation_activity_age_s
            if conversation_activity_age_s() < 15.0:
                return True
        except Exception:
            pass
        return False

    def _timeout_sleep_reason(self, age: float | None = None,
                              absent: float | None = False) -> str | None:
        """Which return-to-sleep rule fires, or None to keep waiting.

        ``absent is False`` (the default) means read :meth:`person_absent_s`.
        Pass ``None`` to simulate a vision error / never-seen tick.
        Activity-age read failures propagate so the inactivity loop can retry
        without treating them as infinite idle.
        """
        if self._turn_blocks_sleep():
            return None
        if age is None:
            age = float(self.last_user_event_age())
        if absent is False:
            try:
                absent = self.person_absent_s()
            except Exception:
                absent = None
            vision_ok = absent is not None
        else:
            vision_ok = absent is not None
        hold = self._no_person_aggressive_s()
        if vision_ok and absent is not None and float(absent) >= hold:
            idle = min(float(age), float(absent) - hold)
            if idle >= self._noise_wake_return_s():
                return "no_person"
            return None
        limit = self._return_to_sleep_s()
        if float(age) > limit:
            return "return-to-sleep"
        return None

    def note_engagement(self, kind: str = "chat") -> None:
        """A non-noise transcript, chat turn, or wake word: reset the clock
        and, after a noise wake, upgrade to the longer idle window."""
        try:
            self.touch_activity()
        except Exception:
            log.debug("note_engagement touch failed", exc_info=True)
        if (kind or "").strip().lower() in _ENGAGE_KINDS:
            if self._wake_origin == WAKE_ORIGIN_NOISE:
                self._wake_return_upgraded = True

    def _commit_timeout_sleep(self, reason: str = "return-to-sleep") -> object:
        """Unlocked silent sleep from the inactivity timer. Logs origin + idle."""
        try:
            idle_s = float(self.last_user_event_age())
        except Exception:
            idle_s = float("nan")
        try:
            absent = self.person_absent_s()
        except Exception:
            absent = None
        if reason == "no_person":
            log.info("return-to-sleep: origin=%s reason=no_person absent=%s",
                     self._wake_origin or "unknown",
                     "n/a" if absent is None else f"{absent:.1f}")
        else:
            log.info("return-to-sleep: origin=%s idle=%.1fs reason=%s",
                     self._wake_origin or "unknown", idle_s, reason)
        try:
            return self.sleep(reason=reason, lock=None)
        except TypeError:
            try:
                return self.sleep(reason=reason)
            except TypeError:
                return self.sleep(reason)

    # ---- voice release of a locked sleep (issue #62) ------------------------

    def _begin_voice_release(self, model_name: str) -> None:
        """Locked + wake word: open ONE short in-memory listen window."""
        try:
            if not _voice_release.enabled() or self._release_busy.is_set():
                return
            lst = self._listener
            if lst is None or not hasattr(lst, "frame_tap"):
                return
            self._release_busy.set()
            win = _voice_release.ReleaseWindow()
            lst.frame_tap = win.push
            threading.Thread(target=self._voice_release_worker,
                             args=(win, lst, model_name),
                             name="voice-release", daemon=True).start()
            log.info("voice release: listening for 'unlock sleep' / 'wake up "
                     "for real' (window <= %.0fs, in memory only)", win.max_s)
        except Exception:
            self._release_busy.clear()
            log.debug("voice release start failed (non-fatal)", exc_info=True)

    def _transcribe_release(self, pcm: bytes) -> str | None:
        """On-board STT of the held window (injectable in tests)."""
        from ..conversation import onboard_stt
        return onboard_stt.shared().transcribe_pcm16(pcm, 16000)

    def _voice_release_worker(self, win, lst, model_name: str) -> None:
        action = None
        try:
            win.wait()
        finally:
            try:
                lst.frame_tap = None
            except Exception:
                pass
            win.close()
        try:
            if win.speech_seen and not self._stop.is_set():
                pcm = win.take_audio()
                try:
                    text = self._transcribe_release(pcm)
                finally:
                    del pcm                       # never kept, never written
                action = _voice_release.classify(text)
            log.info("voice release: decision=%s", action or "no match")
            if action is None or not self._sleep_locked():
                return
            if action == _voice_release.ACTION_UNLOCK:
                self._sleep_unlock(reason="voice")
            elif action == _voice_release.ACTION_WAKE:
                self.wake(reason="voice-release", start_conversation=True,
                          deliberate=True)
        except Exception:
            log.warning("voice release failed (non-fatal)", exc_info=True)
        finally:
            self._release_busy.clear()

    # ---- noise-to-Statue (issue #63) -----------------------------------------

    def _attach_listener_taps(self) -> None:
        lst = self._listener
        if lst is not None:
            try:
                lst.noise_tap = self._on_noise_sample
            except Exception:
                log.debug("attach noise tap failed (non-fatal)", exc_info=True)

    def _noise_wake_blocked(self) -> bool:
        """Cheap gate, safe on the audio thread: noise only counts for an
        unlocked, un-e-stopped, un-guarded SLEEPING Reachy."""
        return (self.state.current != State.SLEEPING
                or self._guard_mode_active
                or self._motor_estop.is_set()
                or self._noise_busy.is_set()
                or not _noise_wake.user_enabled()
                or self._sleep_locked()
                # Issue #259: Reachy's own voice (e.g. a spoken status
                # announcement while asleep) is not noise.
                or _noise_wake.own_speech_active())

    def _on_noise_sample(self, rms: float) -> None:
        """One mic-block RMS from the wake-word listener's audio thread."""
        try:
            if self._noise_wake_blocked():
                if self._noise_policy._above_since is not None:
                    self._noise_policy.reset()
                return
            asleep_for = time.monotonic() - self._sleep_since_mono
            if self._noise_policy.feed(rms, asleep_for_s=asleep_for):
                self._noise_busy.set()
                threading.Thread(target=self._noise_wake_worker,
                                 args=("noise",), name="noise-to-statue",
                                 daemon=True).start()
        except Exception:
            log.debug("noise sample failed (non-fatal)", exc_info=True)

    def _noise_wake_worker(self, reason: str) -> None:
        try:
            self.noise_to_statue(reason)
        except Exception:
            log.warning("noise-to-statue failed (non-fatal)", exc_info=True)
        finally:
            self._noise_busy.clear()

    def noise_to_statue(self, reason: str = "noise") -> bool:
        """SLEEPING (unlocked) -> Statue rest: peek pose, then motors off.

        No chat, no greeting, no volume restore. The wake word / a wave
        stands it up. Issue #89: briefly torque on to ease a side-tilted
        peek so the camera clears the torso shroud after gravity sag;
        Sleep's own full rest is unchanged.
        """
        with self._lifecycle_lock:
            if (self.state.current != State.SLEEPING or self._sleep_locked()
                    or self._motor_estop.is_set() or self._guard_mode_active):
                return False
            log.info("noise-to-statue: sustained noise (threshold %.3f) — "
                     "Sleep -> Statue rest (peek then motors off), no chat",
                     self._noise_policy.last_threshold)
            self._clear_sleep_sensitivity()
            if not self.state.transition(State.IDLE,
                                         reason=f"noise:{reason}"):
                return False
            # Start the return-to-sleep clock now, not after the peek: the
            # inactivity loop can tick while the peek eases and would read
            # the stale pre-sleep stamp (idle=hours) and sleep at once.
            self._record_wake_origin(f"noise:{reason}")
            # Resting start: the subconscious must not enable/wake_up. Make
            # sure torque really is off first, then the peek briefly
            # enables, eases, and disables again.
            if self._daemon_motor_mode() != daemon_motors.MODE_DISABLED:
                self._ensure_torque_off("noise-to-statue", animate=False)
            if not self._apply_statue_peek():
                return False
            self._boot_rest_pending = True
            self._spawn_subconscious()
            self._wait_in_statue = True
            trigger = "noise" if reason == "noise" else "request"
            self._enter_statue(trigger, resting=True)
            if trigger == "noise":
                mode_history.wake("noise")
            return True

    def request_statue_rest(self, reason: str = "request") -> tuple[bool, str]:
        """On-request motors-off Statue: Sleep (unlocked full rest) -> Statue.

        Reuses :meth:`noise_to_statue` for the Sleep -> Statue hop (including
        the peek). Refused with a clear reason under sleep lock or e-stop.
        Existing motors-on ``wake:statue`` is a different path.
        """
        if sleep_lock.is_locked():
            log.info("statue_rest refused: sleep lock is set (%s)", reason)
            return False, "sleep lock is set"
        if self._motor_estop.is_set() or estop_latch.is_latched():
            log.info("statue_rest refused: e-stop is set (%s)", reason)
            return False, "e-stop is set"
        if self._guard_mode_active:
            log.info("statue_rest refused: guard mode is active (%s)", reason)
            return False, "guard mode is active"
        if self.state.current != State.SLEEPING:
            if not self.sleep(reason=f"statue_rest:{reason}", lock=False):
                return False, "could not rest"
        if sleep_lock.is_locked():
            return False, "sleep lock is set"
        if self._motor_estop.is_set() or estop_latch.is_latched():
            return False, "e-stop is set"
        if not self.noise_to_statue(reason):
            if self._motor_estop.is_set() or estop_latch.is_latched():
                return False, "e-stop is set"
            if sleep_lock.is_locked():
                return False, "sleep lock is set"
            return False, "could not enter statue rest"
        return True, "ok"

    def _statue_peek_blocked(self) -> bool:
        return (self._motor_estop.is_set() or estop_latch.is_latched()
                or sleep_lock.is_locked())

    def _apply_statue_peek(self) -> bool:
        """Ease the sneaky-peek pose, then drop torque. False if blocked."""
        if self._statue_peek_blocked():
            return False
        from . import statue_peek
        pose = statue_peek.peek_pose()
        log.info("statue peek: yaw=%.1f pitch=%.1f roll=%.1f ease=%.2fs "
                 "hold=%.2fs (create_head_pose deg; neg pitch = look up)",
                 pose.yaw_deg, pose.pitch_deg, pose.roll_deg,
                 pose.ease_s, pose.hold_s)
        ok = statue_peek.apply_peek(
            self._reachy, blocked_fn=self._statue_peek_blocked)
        self._record_peek_view()
        # Issue #93 — peek changes the view; wait, then hard re-seed
        # stage 1 from the parked frame (do not EMA the peek-time bg).
        self._wave_on_view_change(settle=True)
        if not ok:
            log.info("statue peek: aborted (sleep lock or e-stop)")
        return ok

    def _record_peek_view(self) -> None:
        """In-memory frame → metrics-only occlusion log. Never writes images."""
        try:
            from . import statue_peek
            frame = None
            reachy = self._reachy
            media = getattr(reachy, "media", None) if reachy is not None else None
            if media is not None:
                try:
                    frame = media.get_frame()
                except Exception:
                    frame = None
            report = statue_peek.analyze_peek_view(frame)
            statue_peek.write_peek_view(report)
            log.info("statue peek view: occluded=%s bottom_uniformity=%s",
                     report.get("occluded"), report.get("bottom_uniformity"))
        except Exception:
            log.debug("statue peek view check failed (non-fatal)",
                      exc_info=True)

    def _amp_remember(self) -> None:
        """Sleep: note the amp (``PCM,1``) level BEFORE the fade moves it."""
        try:
            self._amp.remember()
        except Exception:
            log.debug("sleep amp remember failed (non-fatal)", exc_info=True)

    def _fade_to_silence_then_mute_amp(self) -> None:
        """Fade-thread body: the (#53 dual-PCM) fade to 0%, then — unless a
        wake cancelled it — drop + MUTE the amp control. Done after the fade
        because each fade step re-``unmute``s both PCM indices."""
        self._volume.fade_to_silence(cancel_fn=self._volume_fade_cancel.is_set)
        if (not self._volume_fade_cancel.is_set()
                and self.state.current == State.SLEEPING):
            self._amp_down_for_sleep()

    def _amp_down_for_sleep(self) -> None:
        """Sleep: drop the speaker amp (``PCM,1``). Best-effort."""
        try:
            self._amp.down_for_sleep()
        except Exception:
            log.debug("sleep amp down failed (non-fatal)", exc_info=True)

    def _amp_restore(self, reason: str) -> None:
        """Genuine wake / chat entry: restore the speaker amp — but never
        while the sleep lock holds (nothing may raise it while asleep)."""
        if self._sleep_locked():
            log.info("sleep amp: restore refused while sleep-locked (%s)", reason)
            return
        try:
            self._amp.restore()
        except Exception:
            log.debug("sleep amp restore failed (non-fatal)", exc_info=True)

    def _wake_hard_locked(self) -> bool:
        """M91 — True iff a wake is HARD-locked out right now by the M89 curve.

        Asks the listener whether it is inside the sleep hard-lockout window
        (the ~10 s shut-out after sleep where the audio path drops every real
        detection). Used to keep the WebUI ``simulate_wake`` verb faithful: a
        sim wake bypasses the audio loop, so without this it could wake the
        robot during a window a real audio wake can't cross.

        Best-effort by design — a missing listener (tests / pre-run()), a
        listener without the method, or any error all read as "not locked" so
        the sim button is never wedged. Mirrors the permissive failure mode of
        the other listener wrappers above.
        """
        if self._listener is None:
            return False
        try:
            return bool(self._listener.is_wake_locked())
        except Exception:
            log.debug("wake-lock probe failed (non-fatal); treating as unlocked",
                      exc_info=True)
            return False

    def _start_volume_fade_to_silence(self) -> None:
        """Kick off a background fade of the ALSA volume down to silence (sleep).

        Spawns a DAEMON thread running ``volume.fade_to_silence`` so the ~10 s
        fade does NOT delay the sleep transition. The fade is cancellable: it
        polls ``self._volume_fade_cancel.is_set`` before every step, so a genuine
        wake (which sets that Event) stops the dive promptly. We clear the Event
        first so a fade started after a prior wake isn't instantly cancelled, and
        we don't start a second fade if one is still running.

        Best-effort: thread-spawn / amixer failures are swallowed — a volume
        hiccup must never break the sleep path. No robot connection is touched
        (PCM is a system mixer).
        """
        try:
            t = self._volume_fade_thread
            if t is not None and t.is_alive():
                # A fade is already in flight (e.g. rapid re-sleep); let it run.
                log.debug("volume fade already running — not starting another")
                return
            # Clear any stale cancel from a previous wake so this fade can run.
            self._volume_fade_cancel.clear()
            t = threading.Thread(
                target=self._fade_to_silence_then_mute_amp,
                name="guardian-volume-fade",
                daemon=True,
            )
            self._volume_fade_thread = t
            t.start()
            log.info("volume: fading to silence on sleep (background)")
        except Exception:
            log.debug("starting volume fade failed (non-fatal)", exc_info=True)

    def _restore_volume_on_wake(self, *, force: bool = False) -> None:
        """Cancel any in-flight sleep fade and snap the volume back to full (wake).

        Sets the cancel Event so a still-running ``fade_to_silence`` stops at its
        next step, then calls ``volume.restore_full()`` (preferred level,
        capped at the night volume_pct inside quiet hours) so the wake
        greeting is audible. MUST be called BEFORE the greeting is enqueued.

        Exception: when Animation audio master is **completely silent** (sidecars
        off + operator-latched volume 0), keep the speaker at 0% so wake does not
        undo the belt-and-braces mute. Operator re-enables SFX to restore.
        ``force=True`` (urgent notify) always snaps to 100% so the announce
        is audible even if SFX mute-all is latched.

        Best-effort: never raises into the wake path; default behaviour unchanged
        if the mixer can't be moved. No robot connection is touched.
        """
        # Speaker amp (PCM,1) back up first — refused while sleep-locked.
        self._amp_restore("wake")
        try:
            # Signal any in-flight fade to stop diving. We do NOT join the fade
            # thread: it's a daemon polling this Event and will exit on its own;
            # restore_full() below overrides whatever level it last set anyway.
            self._volume_fade_cancel.set()
            try:
                from ..expression.animation_audio import pre_silent_volume
                if not force and pre_silent_volume() is not None:
                    self._volume.set_percent(0)
                    log.info(
                        "volume: kept at 0%% on wake (operator mute-all latched)"
                    )
                    return
            except Exception:
                log.debug(
                    "volume: SFX-silent check failed; restoring full",
                    exc_info=True,
                )
            self._volume.restore_full()
            log.info("volume: restored to full on wake")
        except Exception:
            log.debug("restoring volume on wake failed (non-fatal)", exc_info=True)

    def _reconcile_wake_arm_for_conversation(self) -> None:
        """Folded-app wake-word lockout while awake.

        Wake-word is Sleep/Statue only. While awake (Active / Guard / Puppet /
        mid-chat) this tick **only disarms** — it never re-arms when chat goes
        quiet. Statue (issue #48) is exempt: it keeps the wake-word armed.
        Re-arm happens solely via ``sleep()`` / Sleep-policy reconcile.

        Opt-in (``manage_wake_for_conversation``): the standalone guardian keeps
        historical wake()/sleep() arming; only the folded app enables this.
        """
        if not self._manage_wake_for_conv:
            return
        if self._listener is None or self.state.current == State.SLEEPING:
            return
        # Statue (issue #48) is the one awake state that keeps the wake-word
        # armed — don't fight the Statue arm every supervisor tick.
        if self._wake_word_allowed():
            return
        try:
            from ..behaviours import listening
            if not listening.enabled():
                return
        except Exception:
            pass
        try:
            armed = self._listener.is_armed()
        except Exception:
            log.debug("is_armed probe failed (non-fatal)", exc_info=True)
            return
        if armed:
            log.info(
                "awake — disarming wake-word (Sleep-only policy; state=%s)",
                self.state.current.value,
            )
            self._disarm_wake_word()
            self._publish_state()

    def _record_mode(self, reason: str, *, resting: bool | None = None) -> None:
        """Observe completed mode changes without polling the motor or SDK."""
        if self.state.current == State.SLEEPING:
            mode = "sleep"
        elif self._motor_estop.is_set():
            mode = "unknown"
        elif self._guard_mode_active:
            mode = "guard"
        elif self._statue:
            if resting is None:
                owner = getattr(self, "_subconscious", None)
                resting = getattr(owner, "motors_resting", None)
            mode = "statue_rest" if resting is True else "statue"
        elif self._chat_active():
            mode = "chat"
        else:
            mode = "active"
        mode_history.mode(mode, reason)

    # ---- listening antenna indicator (issue #259) ----------------------------

    def _indicator_mode(self) -> str:
        """Mode as the antenna indicator sees it.

        Statue counts only while it is genuinely waiting (IDLE, no chat), the
        same window in which it arms the wake word. A Statue chat is awake.
        """
        if self.state.current == State.SLEEPING:
            return "sleep"
        if self._motor_estop.is_set():
            return "unknown"
        if self._guard_mode_active:
            return "guard"
        if (self._statue and self.state.current == State.IDLE
                and not self._chat_active()):
            owner = getattr(self, "_subconscious", None)
            resting = getattr(owner, "motors_resting", None)
            return "statue_rest" if resting is True else "statue"
        if self._chat_active():
            return "chat"
        return "active"

    def _noise_wake_listening(self) -> bool:
        """True while noise-to-Statue (issue #63) can fire.

        Same gate as :meth:`_noise_wake_blocked` minus the transient
        in-flight flag, plus a live listener (its mic stream feeds the noise
        tap even while the wake word is paused).
        """
        try:
            return (self._listener is not None
                    and not self._stop.is_set()
                    and self.state.current == State.SLEEPING
                    and not self._guard_mode_active
                    and not self._motor_estop.is_set()
                    and bool(_noise_wake.user_enabled())
                    and not self._sleep_locked())
        except Exception:
            return False

    def _antenna_indicator_target(self) -> list[float] | None:
        return antenna_indicator.target_for(
            self._indicator_mode(),
            wake_listening=self._wake_word_armed(),
            noise_listening=self._noise_wake_listening())

    def _present_antennas(self):
        reachy = self._reachy
        if reachy is None:
            return None
        try:
            getter = getattr(reachy, "get_present_antenna_joint_positions", None)
            if callable(getter):
                pose = getter()
            else:
                pose = reachy.get_current_joint_positions()[1]
            return [float(pose[0]), float(pose[1])]
        except Exception:
            log.debug("antenna indicator: present pose unreadable",
                      exc_info=True)
            return None

    def _antenna_indicator_blocked(self) -> bool:
        try:
            from ..behaviours import antenna as _antenna
            writes = _antenna.allow_writes()
        except Exception:
            writes = False
        return (self._reachy is None or not writes
                or self._motor_estop.is_set() or self._guard_mode_active
                or self._stop.is_set() or self._look_at_busy
                or self._guard_motor_paused)

    def _antenna_indicator_tick(self, *, sync: bool = False) -> bool:
        """Main-loop hook (1 s). Starts a move when the indicator is off.

        ``sync`` runs the move inline (tests). Returns True if a move ran
        (sync) or was started (async). Never raises.
        """
        try:
            t = self._antenna_indicator_thread
            if t is not None and t.is_alive():
                return False
            mode = self._indicator_mode()
            tgt = antenna_indicator.target_for(
                mode, wake_listening=self._wake_word_armed(),
                noise_listening=self._noise_wake_listening())
            if tgt is None:
                self._antenna_ctrl.reset()
                if self._antenna_indicator_shown is not None:
                    self._antenna_indicator_shown = None
                    self._publish_state()
                return False
            if mode == "statue_rest":
                if self._antenna_indicator_shown is not None:
                    self._antenna_indicator_shown = None
                    self._publish_state()
                return False
            if self._antenna_indicator_blocked():
                return False
            present = self._present_antennas()
            want = self._antenna_ctrl.decide(
                mode, wake=tgt[1] == antenna_indicator.LEFT_UP,
                noise=tgt[0] == antenna_indicator.RIGHT_UP, present=present)
            if want is None:
                shown = antenna_indicator.describe(tgt)
                if present is not None and shown != self._antenna_indicator_shown:
                    self._antenna_indicator_shown = shown
                    self._publish_state()
                return False
            if sync:
                return self._antenna_indicator_move(want)
            self._antenna_indicator_thread = threading.Thread(
                target=self._antenna_indicator_move, args=(want,),
                name="antenna-indicator", daemon=True)
            self._antenna_indicator_thread.start()
            return True
        except Exception:
            log.debug("antenna indicator tick failed (non-fatal)",
                      exc_info=True)
            return False

    def _antenna_indicator_move(self, want: list[float]) -> bool:
        """One indicator move under the lifecycle lock. Never raises.

        Holding the lock keeps it from interleaving with sleep / wake /
        noise-to-Statue, which also drive the shared handle.
        """
        if not self._lifecycle_lock.acquire(timeout=0.5):
            return False
        try:
            if (self._antenna_indicator_target() != want
                    or self._antenna_indicator_blocked()):
                return False
            self._antenna_indicator_busy = True
            try:
                # The service publishes an in-flight write before checking our pause.
                if not self._wait_subconscious_motor_idle(2.0):
                    return False
                if self._antenna_indicator_blocked() or self._antenna_indicator_target() != want:
                    return False
                if self._indicator_mode() == "statue_rest":
                    return False
                mode = self._daemon_motor_mode()
                if mode not in (daemon_motors.MODE_DISABLED, daemon_motors.MODE_ENABLED):
                    self._antenna_ctrl.note_result(want, ok=False, present=None)
                    return False
                motors_disabled = mode == daemon_motors.MODE_DISABLED
                if motors_disabled and self._indicator_mode() != "sleep":
                    return False
                shown = antenna_indicator.describe(want)
                ok = antenna_indicator.apply_pose(
                    self._reachy, want, motors_disabled=motors_disabled)
            finally:
                self._antenna_indicator_busy = False
            present = self._present_antennas()
            self._antenna_ctrl.note_result(want, ok=ok, present=present)
            if motors_disabled:
                try:
                    from ..subconscious import motor_state
                    motor_state.write_motors_resting()
                except Exception:
                    log.debug("antenna indicator: write_motors_resting failed",
                              exc_info=True)
            landed = ok and (present is None
                             or antenna_indicator.matches(present, want))
            if not landed:
                log.warning("antenna indicator: move did not land "
                            "(ok=%s present=%s want=%s)", ok, present, want)
            self._antenna_indicator_shown = shown if landed else None
            self._publish_state()
            return landed
        except Exception:
            log.warning("antenna indicator move failed (non-fatal)",
                        exc_info=True)
            return False
        finally:
            self._lifecycle_lock.release()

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

    # ---- M86: guard-mode action-wakeword + patrol thread ----------------

    def _boot_into_guard(self) -> None:
        """Guard-on-boot worker: wait until the subconscious has connected +
        energized the motors, then enter guard mode. Spawned from run() only
        when the guard-on-boot flag is set. Bounded + best-effort.

        The wait matters: guard mode pauses the subconscious's motor writes
        (M86.2), so entering BEFORE the subconscious's initial energize would
        leave the patrol driving limp motors. We poll the motor-state contract
        for ``motors_at_rest == False`` (the subconscious flips it on connect).
        """
        from ..subconscious import motor_state

        deadline = time.monotonic() + 90.0
        while not self._stop.is_set() and time.monotonic() < deadline:
            st = motor_state.read_state(same_process=True)  # #54 staleness
            if st is not None and st.get("motors_at_rest") is False:
                break  # subconscious connected + motors energized
            self._stop.wait(1.5)
        if self._stop.is_set() or self._guard_mode_active:
            return  # shutting down, or a wake-word already started a patrol
        log.info("guard-on-boot: motors energized — entering guard mode")
        try:
            self._handle_guard_wake(GUARD_WAKE_MODEL)
        except Exception:
            log.exception("guard-on-boot: enter guard failed")

    def _boot_into_sleep(self) -> None:
        """Boot-mode 'sleep' worker: wait until the subconscious has energised
        the motors, then go to sleep so the robot powers on quietly and rests
        until a wake-word. Spawned from run() only when boot mode is 'sleep'.

        Mirrors :meth:`_boot_into_guard`: we wait for the subconscious to
        connect + energise (``motors_at_rest == False``) before sleeping, so the
        graceful ``sleep()`` teardown (stop subconscious, re-arm wake-word, fade
        volume) runs against a fully-up robot rather than racing the initial
        energise. Bounded + best-effort; a wake-word that arrives first wins
        (we bail if no longer the boot path)."""
        from ..subconscious import motor_state

        # Issue #59 — a rested boot (daemon motors disabled) never energises:
        # wait for the subconscious to publish its resting start instead, so
        # sleep()'s teardown sees rested_on_shutdown and never animates.
        want_rest = bool(self._boot_rested)
        deadline = time.monotonic() + (30.0 if want_rest else 90.0)
        while not self._stop.is_set() and time.monotonic() < deadline:
            st = motor_state.read_state(same_process=True)  # #54 staleness
            if st is not None and st.get("motors_at_rest") is want_rest:
                break  # subconscious connected (+ energised, unless rested)
            self._stop.wait(0.5 if want_rest else 1.5)
        # Bail if shutting down, already asleep, or a wake-word/guard already
        # moved us out of the plain boot-idle state.
        if self._stop.is_set() or self.state.current == State.SLEEPING:
            return
        if self._guard_mode_active:
            return  # a guard wake beat us to it — don't sleep out from under it
        log.info("boot mode sleep: motors %s — going to sleep",
                 "resting (rested boot)" if want_rest else "energized")
        try:
            self.sleep("boot")
        except Exception:
            log.exception("boot mode sleep: sleep failed")

    def _handle_guard_wake(self, model_name: str, *, force: bool = False) -> None:
        """M86 — the guard action-wakeword: TOGGLE the watchful patrol.

        Mirrors ``_handle_help_wake`` (runs under ``_lifecycle_lock``):

          * Mid-interaction (LISTENING/THINKING/SPEAKING/MUTED) → ignored for
            *voice* (force=False). The mic is disarmed during a conversation
            anyway (M59.7); belt-and-braces.
          * force=True (WebUI enter_guard): leave mid-interaction, stop the
            conversation, drop to IDLE, then ENTER. An explicit operator click
            must not be silently ignored — that left Guard "engaged" in the UI
            with no patrol / no camera frames.
          * From SLEEPING → wake just enough to watch: energise + go IDLE +
            spawn the subconscious (so TTS announces work). We do NOT call
            ``conscious.start()`` (no conversation) and do NOT switch persona.
          * Then TOGGLE guard mode: ENTER always stops conversation (via
            ``_enter_guard_mode``), announces "Entering guard mode…", publishes
            ``guard_mode_engaged=True`` and starts the patrol thread; EXIT
            announces "Leaving guard mode." and stops the patrol. Persona is
            left alone.
        """
        with self._lifecycle_lock:
            if self._motor_estop.is_set() and not self._guard_mode_active:
                # Issue #54 — patrol needs motors; entering under e-stop used
                # to spawn a fresh (unlatched) subconscious that energised.
                log.warning("guard enter refused: e-stop latched "
                            "(send enable_motors first)")
                return
            cur = self.state.current
            if cur in (State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED):
                if not force:
                    log.info("guard wake ignored mid-interaction (state=%s)", cur.value)
                    return
                # Explicit operator request — leave mid-interaction for IDLE so
                # _enter_guard_mode can stop conv + engage cleanly.
                log.info(
                    "guard enter forced mid-interaction (state=%s) — "
                    "leaving chat for patrol",
                    cur.value,
                )
                if not self.state.transition(
                        State.IDLE, reason=f"guard:{model_name}"):
                    log.warning(
                        "guard enter: could not leave %s for IDLE — aborting",
                        cur.value)
                    return
            elif cur == State.SLEEPING and self._sleep_locked() and not force:
                self._note_sleep_lock_block(f"guard wake ({model_name})")
                return
            elif cur == State.SLEEPING:
                if force and self._clear_sleep_lock(f"enter_guard:{model_name}"):
                    log.info("guard enter (operator) cleared the sleep lock")
                log.info("guard wake from SLEEPING: waking to IDLE to watch (no conv)")
                if not self.state.transition(State.IDLE, reason=f"guard:{model_name}"):
                    return
                self._spawn_subconscious()
                # Restore volume: we woke from SLEEPING (the fade may have muted
                # us) and the guard enter/exit announces below are spoken — make
                # them audible. Best-effort; cancels any in-flight fade.
                self._restore_volume_on_wake()
                try:
                    self._enqueue_look_ahead()
                except Exception:
                    log.debug("guard look-ahead enqueue failed (non-fatal)",
                              exc_info=True)
            if not self._guard_mode_active:
                self._enter_guard_mode(model_name)
            else:
                self._exit_guard_mode(model_name)
        try:
            self.touch_activity()
        except Exception:
            log.exception("touch_activity failed in guard wake")

    def _enter_guard_mode(self, model_name: str) -> None:
        """Engage guard mode (caller holds ``_lifecycle_lock``).

        Announces (BASE/default voice — TTS-only, NO body primitive, so the
        announce doesn't fight the patrol thread for the motors), flips the
        ambient-suppression flag, publishes ``guard_mode_engaged=True`` and
        starts the patrol thread. Best-effort throughout: a publish/announce
        failure must not leave the flag half-set, so the flag flip + thread
        start come last and are the authoritative state.

        Always ends any live conversation first: Active → Guard must hang up
        chat so the patrol owns the robot (and the operator is not talking
        while the camera patrol runs).
        """
        log.info("ENTER guard mode (wake=%s)", model_name)
        self._cancel_look_at("guard")
        if self._look_at_busy:
            log.warning("Guard handoff deferred while look-at is still writing")
            return
        # Guard excludes Statue (the patrol owns camera + motors).
        self._drop_statue("guard")
        # Conversation is Active-only: hang up on every enter path (WebUI
        # Active→Guard, voice alexa, mid-interaction force). No-op when idle.
        self._stop_conversation(reason=f"enter_guard:{model_name}")
        # Pre-synth indoor alert lines (weapon / 2+ people / enter / exit)
        # if the phrase bank or system voice changed since boot. Hits the
        # same WAV cache the executor already plays; skip when current.
        try:
            self.ensure_guard_alert_cache()
        except Exception:
            log.debug("ENTER guard: alert-cache ensure failed (non-fatal)",
                      exc_info=True)
        # Wake-word is Sleep-only — drop the TFLite pool before patrol
        # vision (Haar/YOLO) can load.
        try:
            self._prepare_vision_budget()
        except Exception:
            log.debug("ENTER guard: vision budget failed (non-fatal)",
                      exc_info=True)
        # Announce with primitive (gesture) so switching *to* guard plays a
        # visible animation/ack (persona wake_emotion + speech). The desire is
        # processed while the subconscious still owns motors briefly; the
        # patrol's ENTER barrier waits for the busy event to clear before the
        # first pan, so the entry gesture finishes cleanly then the patrol
        # thread takes over as sole driver for sweeps.
        self._enqueue_announce_desire(
            "Entering guard mode. I'll keep watch.",
            reason="guard", with_primitive=True,
        )
        # Suppress the subconscious's own autonomous primitive motion while the
        # patrol thread owns the motors (see _guard_patrol_loop safety note).
        self._guard_suppress_ambient = True
        # Issue #54 — Statue may have rested the motors (torque off): bring
        # them up BEFORE the pause below, which blocks the subconscious's own
        # energise; otherwise the patrol pans limp motors.
        self._ensure_motors_energized("guard", timeout_s=6.0)
        # M86.2 — pause ALL subconscious motor WRITES (not just the antenna):
        # queued MotionDesires execute TTS-only and the wake-up/energize on a
        # respawn is skipped, so the patrol thread is the genuine sole driver.
        self._guard_motor_paused = True
        # Set the active flag BEFORE starting the patrol thread: the loop guards
        # on ``self._guard_mode_active``, so flipping it first avoids a race
        # where the freshly-started thread reads it as False and exits at once.
        self._guard_mode_active = True
        self._publish_guard_state(True)
        # M24/bug9 — the flags + the published engaged=True are committed before
        # the side effect that justifies them (the patrol thread). If
        # _start_guard_patrol fails (threading.Thread.start() can raise
        # RuntimeError under thread/resource exhaustion), guard would be left
        # "engaged but inert": motors paused (subconscious TTS-only), engaged=True
        # published, but NOTHING actually patrolling. Roll the flags back and
        # re-publish engaged=False so the state is consistent and a later guard
        # word / wake can cleanly re-enter.
        try:
            self._start_guard_patrol()
            self._record_mode(mode_history.guard_trigger(model_name))
        except Exception:
            log.exception("ENTER guard mode: patrol spawn failed — rolling back "
                          "guard flags (guard NOT engaged)")
            self._guard_suppress_ambient = False
            self._guard_motor_paused = False
            self._guard_mode_active = False
            self._publish_guard_state(False)

    def _exit_guard_mode(self, model_name: str) -> None:
        """Disengage guard mode (caller holds ``_lifecycle_lock``).

        Announces, stops + joins the patrol thread, clears the suppression flag
        and publishes ``guard_mode_engaged=False``. Does NOT touch persona or
        the conversation. Safe to call when already disengaged (the stop is
        idempotent).

        M24/bug3 — the EXIT race. ``_stop_guard_patrol`` joins with only a
        BOUNDED timeout; if the patrol thread is wedged inside a slow robot call
        it can still be ALIVE (and still able to issue one more motor command
        after that call returns) past the join. Unconditionally clearing
        ``_guard_motor_paused`` here would re-enable subconscious motor writes
        with the patrol still running => two concurrent owners on the one
        ReachyMini. So we only RESUME the subconscious (clear the pause +
        publish engaged=False) when the patrol is CONFIRMED stopped. If the join
        timed out we keep the subconscious motor-PAUSED (TTS-only, SAFE) and the
        stream gated open (the patrol is still publishing frames); the
        subconscious-supervisor reconcile clears the pause + restores body-yaw +
        publishes engaged=False once the thread truly dies."""
        log.info("EXIT guard mode (wake=%s)", model_name)
        # Announce (with gesture by default) + after we hand motors back,
        # an explicit wake-ack flick so switching *away* from guard always
        # produces a visible body animation (user expectation on tab click).
        self._enqueue_announce_desire(
            "Leaving guard mode.", reason="guard", with_primitive=True,
        )
        stopped = self._stop_guard_patrol()
        # Always exit guard mode itself: the active flag is what the reconcile
        # (and a fresh ENTER) key on. _guard_suppress_ambient is the weaker M86.1
        # gate; clearing it is harmless because while the patrol may still be
        # alive we KEEP the stronger _guard_motor_paused set below.
        self._guard_suppress_ambient = False
        self._guard_mode_active = False
        if stopped:
            # M86.2 — patrol confirmed stopped: resume subconscious motor writes.
            # The subconscious re-energises on its next non-paused desire (its
            # _wake_motors fires because motor_paused_fn now reads False).
            self._guard_motor_paused = False
            self._publish_guard_state(False)
            if model_name != "sleep":
                self._record_mode(mode_history.guard_trigger(model_name))
            # Visible ack so leaving guard via mode tab click plays animation.
            try:
                self._enqueue_wake_ack_flick()
            except Exception:
                log.debug("exit guard flick failed (non-fatal)", exc_info=True)
        else:
            # Wedged patrol: leave _guard_motor_paused TRUE so the subconscious
            # stays TTS-only (single owner preserved), and DO NOT publish
            # engaged=False yet — the patrol is still driving the camera, so the
            # live stream should stay up until the reconcile sees the thread die.
            log.warning("EXIT guard mode: patrol still alive past join — "
                        "subconscious stays motor-paused; reconcile pending")

    def _reconcile_guard_patrol_exit(self) -> None:
        """M24/bug3 — finish a deferred guard EXIT once the wedged patrol dies.

        When ``_exit_guard_mode`` could not confirm the patrol thread stopped
        within the bounded join it left the subconscious motor-PAUSED (TTS-only,
        SAFE) and the guard-engaged flag published True, deferring the cleanup to
        here. The subconscious-supervisor calls this each tick (under
        ``_lifecycle_lock``). The instant guard is no longer active AND the
        patrol thread has truly died AND the subconscious is still paused, we
        resume the subconscious (clear the pause), restore the SDK's automatic
        body-yaw the wedged thread never got to restore, null the thread ref, and
        publish engaged=False.

        Re-enter safe: a fresh ENTER sets ``_guard_mode_active`` True again, so
        the ``not self._guard_mode_active`` guard makes this a no-op then (the new
        patrol owns the motors and the subconscious must stay paused). Cheap +
        idempotent: a no-op on every normal tick (no wedged thread)."""
        with self._lifecycle_lock:
            if self._guard_mode_active:
                return
            t = self._guard_thread
            if t is None or t.is_alive():
                return  # no deferred-exit thread, or it's still wedged-alive
            if not self._guard_motor_paused:
                return  # already reconciled / normal exit already cleaned up
            log.info("guard EXIT reconcile: wedged patrol thread has died — "
                     "resuming subconscious + restoring body-yaw + publishing "
                     "guard disengaged")
            self._guard_thread = None
            if self._guard_yaw_restore_pending:
                self._set_automatic_body_yaw(self._reachy, True)
                self._guard_yaw_restore_pending = False
            self._guard_motor_paused = False
            self._publish_guard_state(False)
            self._record_mode("guard")

    def _publish_guard_state(self, engaged: bool) -> None:
        """Publish the guardian state carrying ``guard_mode_engaged`` (M86).

        Best-effort (write_guardian_state is itself no-raise): a publish
        failure must never break the toggle. Reuses the live state + armed flag
        so the WebUI's existing reader sees a consistent payload. Disengaging
        also CLEARS the lock-on (no lock-on is possible with guard off) so a
        stale "locked on" badge can't outlive guard mode."""
        if not engaged:
            self._guard_locked_on = False
            self._guard_tracked_label = None
            self._guard_body_yaw = None
            self._guard_yaw_extent = None
        try:
            live_contracts.write_guardian_state(
                self.state.current.value,
                wake_word_armed=self._wake_word_armed(),
                guard_mode_engaged=engaged,
                guard_locked_on=self._guard_locked_on,
                guard_tracked_label=self._guard_tracked_label,
                guard_body_yaw=self._guard_body_yaw,
                guard_yaw_extent=self._guard_yaw_extent,
                wake_origin=self._wake_origin,
                person_absent_s=self.person_absent_s(),
                statue=bool(getattr(self, "_statue", False)),
                preserve_guard=False,
            )
        except Exception:
            log.debug("publish guard state failed (non-fatal)", exc_info=True)

    def _publish_guard_lockon(self, controller) -> None:
        """Publish the patrol's live lock-on + position after a ``step()``.

        Called after every ``controller.step()``: when the controller's tracking
        state (``tracking`` / ``tracked_label``) OR its commanded position
        (``current_yaw`` / ``yaw_extent``) differs from what we last published,
        refresh the cached fields and re-publish so the WebUI lock-on badge and
        angle slider follow the patrol in near real time. A no-op when nothing
        changed, so a steady-state step costs only a few attribute reads.
        Best-effort + fully guarded — a publish hiccup must never disturb the
        patrol loop (the SOLE motor driver while engaged)."""
        try:
            locked = bool(getattr(controller, "tracking", False))
            label = controller.tracked_label if locked else None
            yaw = getattr(controller, "current_yaw", None)
            extent = getattr(controller, "yaw_extent", None)
            if locked == self._guard_locked_on \
                    and label == self._guard_tracked_label \
                    and yaw == self._guard_body_yaw \
                    and extent == self._guard_yaw_extent:
                return
            self._guard_locked_on = locked
            self._guard_tracked_label = label
            self._guard_body_yaw = yaw
            self._guard_yaw_extent = extent
            self._publish_state()
        except Exception:
            log.debug("publish guard lock-on failed (non-fatal)", exc_info=True)

    def _start_guard_patrol(self) -> None:
        """Spawn the daemon patrol thread (caller holds ``_lifecycle_lock``).

        Clears the stop Event FIRST, *before* the alive-check. Wave-2 QA
        (2026-06-05) found that a fresh ENTER landing while a prior DEFERRED-exit
        patrol thread is still wedged-alive would early-return on is_alive()
        WITHOUT clearing the stop, so when that thread finally unwedged its loop
        guard (``not _guard_stop.is_set()``) was still True and it EXITED —
        leaving guard published engaged but with NO motor owner and the
        subconscious frozen motor-paused (engaged-but-inert; the exact failure
        bug9 prevents, via a path bug9 didn't cover). Clearing the stop first
        RE-ADOPTS the wedged thread: it keeps patrolling under the re-entered
        session instead of exiting, and we still never spawn a second owner."""
        # Re-adopt a still-alive (wedged) thread rather than let it exit on a
        # stale stop: clear BEFORE the alive-check.
        self._guard_stop.clear()
        if self._guard_thread is not None and self._guard_thread.is_alive():
            log.warning("_start_guard_patrol: patrol already running — re-adopted "
                        "the live thread (stop cleared so it keeps patrolling)")
            return
        self._guard_thread = threading.Thread(
            target=self._guard_patrol_loop, name="guardian-guard-patrol",
            daemon=True,
        )
        self._guard_thread.start()
        log.info("guard patrol thread spawned")

    def _stop_guard_patrol(self) -> bool:
        """Signal the patrol thread to stop and join it (caller holds the lock).

        Idempotent + best-effort: tolerates no thread / an already-dead thread.
        The join is bounded so a wedged robot call can't hang the toggle.

        M24/bug3 — RETURNS whether the patrol thread is confirmed STOPPED (True)
        or is still alive past the bounded join (False). The caller
        (_exit_guard_mode) MUST keep the subconscious motor-paused while the
        patrol may still be commanding motors, so it needs to know whether the
        join actually succeeded. When the join times out we DELIBERATELY keep the
        live ``self._guard_thread`` reference (we do NOT null it) so the
        subconscious-supervisor reconcile can poll its ``is_alive()`` and clear
        the pause + restore body-yaw once it truly dies; nulling it here would
        strand the wedged thread invisibly and re-enable two motor owners."""
        self._guard_stop.set()
        t = self._guard_thread
        if t is not None and t.is_alive():
            log.info("stopping guard patrol thread...")
            t.join(timeout=DEFAULT_T_SHUTDOWN_S)
            if t.is_alive():
                log.warning("guard patrol thread did not exit within %ds — "
                            "keeping subconscious motor-paused until it dies "
                            "(reconcile will clear)", DEFAULT_T_SHUTDOWN_S)
                # Keep the reference for the reconcile; do NOT null it.
                return False
        self._guard_thread = None
        return True

    def _set_automatic_body_yaw(self, reachy, enabled: bool) -> None:
        """M86.3 — toggle the SDK's automatic body-yaw derivation (best-effort).

        The guard patrol needs MANUAL control of the base to pan left/right: the
        SDK builds ReachyMini with ``automatic_body_yaw=True`` (its default), so
        the daemon derives ``body_yaw`` from the head pose and overrides the
        manual ``body_yaw`` the patrol commands via ``goto_target`` — leaving the
        base ~centered. We call ``reachy.set_automatic_body_yaw(False)`` on patrol
        ENTER to hand the base to the patrol, and ``True`` on EXIT to restore the
        normal conversation/expression behaviour that relies on it.

        Best-effort by design: a None handle (tests / bench), a vendored SDK
        without the method, or any error is swallowed + logged so toggling it can
        never crash the patrol thread or wedge a later wake. On failure to
        DISABLE, the patrol simply degrades to the pre-fix head-only sweep; the
        RESTORE call in the loop's ``finally`` still runs regardless.
        """
        if reachy is None:
            return
        fn = getattr(reachy, "set_automatic_body_yaw", None)
        if not callable(fn):
            log.debug("set_automatic_body_yaw unavailable on reachy handle "
                      "(enabled=%s) — skipping", enabled)
            return
        try:
            fn(enabled)
            log.info("guard: set automatic_body_yaw=%s", enabled)
        except Exception:
            log.warning("guard: set_automatic_body_yaw(%s) failed (non-fatal)",
                        enabled, exc_info=True)

    def _wait_subconscious_motor_idle(self, timeout_s: float) -> bool:
        """M24/bug1 — bound-wait until the subconscious is NOT mid motor-write.

        The ENTER-race barrier: returns once ``_subconscious_motor_busy`` is
        clear (the subconscious is between motor writes), or after ``timeout_s``
        if a write is wedged. Returns True if it observed idle, False if it
        timed out or the owner could not be checked. The
        subconscious is already motor-PAUSED by the time this runs (set in
        _enter_guard_mode), so only the single already-in-flight write can keep
        the flag set; once it ends the flag stays clear."""
        try:
            ev = self._subconscious_motor_busy
            if not ev.is_set():
                return True
            log.info("guard ENTER: subconscious mid motor-write — waiting up to "
                     "%.1fs before the patrol's first motor command", timeout_s)
            # Event.wait(timeout) returns True when the event is SET; we want to
            # block while it is set, so loop until it is CLEAR or we time out.
            deadline = time.monotonic() + max(0.0, timeout_s)
            while ev.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning("guard ENTER: subconscious still mid motor-write "
                                "after %.1fs — motor handoff deferred",
                                timeout_s)
                    return False
                # Short poll so we wake promptly when the flag clears; the busy
                # window is seconds, this poll cost is negligible.
                time.sleep(min(0.05, remaining))
            log.info("guard ENTER: subconscious motor-idle — patrol proceeding")
            return True
        except Exception:
            log.warning("motor handoff could not verify the active writer", exc_info=True)
            return False

    # Coarse up/down pitch (degrees) for the sweep's string head hints. Small —
    # the body yaw does the real looking; this is just a watchful nod cue.
    _HEAD_HINT_PITCH_DEG = {"up": 6.0, "down": -6.0, "level": 0.0}

    def _guard_head_pose(self, pitch_deg: float = 0.0, yaw_deg: float = 0.0):
        """Create a head pose with optional pitch (nod) and yaw (left/right twist).

        Used both for the sweep's pitch hints and for the patrol head-yaw animation
        sequence (pan base, head full one way, head full back, ...).
        """
        try:
            from reachy_mini.utils import create_head_pose  # type: ignore
            return create_head_pose(
                pitch=float(pitch_deg), yaw=float(yaw_deg), degrees=True
            )
        except Exception:
            log.debug("guard head pose derive failed; body-yaw only",
                      exc_info=True)
            return None

    def _guard_head_pose_for_hint(self, head_hint):
        """Translate a sweep head-hint into a 4x4 head pose.

        A NUMERIC hint is an EXPLICIT absolute pitch in degrees (the WebUI
        head-pitch slider). A STRING hint ("up"/"down"/"level") maps to a small
        coarse pitch. BOTH are built with ``create_head_pose`` (a real, importable
        SDK helper). The previous path derived from ``reachy_mini.INIT_HEAD_POSE``,
        but that constant is NOT in the installed SDK build — the import raised on
        EVERY pan, so this always returned None and guard pans logged ``head=none``
        (the head never moved). Routing through ``create_head_pose`` fixes that.
        Best-effort: returns None only if ``create_head_pose`` itself is
        unavailable, in which case the caller pans on body yaw alone. Never raises
        into the patrol loop."""
        if isinstance(head_hint, (int, float)) and not isinstance(head_hint, bool):
            return self._guard_head_pose(pitch_deg=float(head_hint))
        deg = self._HEAD_HINT_PITCH_DEG.get(head_hint or "level", 0.0)
        return self._guard_head_pose(pitch_deg=deg)

    def _guard_head_pose_up(self, pitch_deg: float):
        """A neutral head pose pitched UP by ``pitch_deg`` degrees (0 = level) —
        the stand-up-straight head pose.

        Built with the SDK's ``create_head_pose`` (a real, importable helper;
        pitch 0 returns the identity/neutral pose). Returns None only if the SDK
        helper isn't importable, in which case the caller pans on body yaw alone.
        Never raises into the patrol loop."""
        return self._guard_head_pose(pitch_deg=pitch_deg)

    def _guard_patrol_loop(self) -> None:
        """Daemon patrol loop — the SOLE motor driver while guard is engaged.

        Builds a :class:`PatrolController` whose injected callables bind to the
        SHARED reachy handle (``self._reachy``) and drives it one ``step()`` at
        a time, sleeping the controller's exponential backoff ``delay`` between
        steps. Loops while guard is engaged and ``_guard_stop`` is not set.

        SAFETY:
          * This thread is the patrol's motor driver, but the subconscious
            thread is ALSO alive and owns the same shared handle. M86.2 makes
            this thread the GENUINE sole driver: on enter we set
            ``self._guard_motor_paused`` (injected into the subconscious as
            ``motor_paused_fn``), which gates EVERY subconscious motor WRITE —
            queued MotionDesires execute TTS-only (announces still SPEAK, no
            primitive), the antenna-idle + micro-expression stand down, the
            wake-up/energize on a (re)spawn is skipped, and the auto-sleep
            goto_sleep/disable is deferred. ``_guard_suppress_ambient`` (M86.1)
            still independently gates the antenna for back-compat. The guard
            announce desires we enqueue carry NO primitive (TTS-only) and speak
            regardless. The flag is read LIVE, so a subconscious respawned by
            the M77 supervisor mid-patrol comes up paused too.
          * The M86.2 fix closed the live-observed race (two concurrent motor
            writers -> "Motor communication error!" -> subconscious killed).
            The motor_watchdog only READS positions (never commands motion), so
            it does not fight the patrol; it observes the patrol's own moves as
            real movement and the subconscious no longer commands play_move
            while paused, so it raises no spurious silent-fail either.
          * Every robot call is wrapped in try/except + logging; this thread
            MUST NEVER crash the guardian.
        """
        from ..guard.patrol import (
            DEFAULT_ALERT_EMOTIONS,
            PatrolController,
            build_sweep_plan,
        )

        reachy = self._reachy
        log.info("guard patrol loop started (reachy=%s)",
                 "shared" if reachy is not None else "none")
        # Acquire the handoff before the upright move, yaw-mode change, or
        # any setup whose finally block can issue motor commands.
        while self._guard_mode_active and not self._stop.is_set() and not self._guard_stop.is_set():
            if (not self._look_at_busy and not self._motor_estop.is_set()
                    and self._wait_subconscious_motor_idle(_guard_enter_motor_wait_s())):
                if (self._guard_mode_active and not self._guard_stop.is_set()
                        and not self._stop.is_set() and not self._motor_estop.is_set()):
                    break
            if self._guard_stop.wait(0.1):
                return
        else:
            return
        # Leave Sleep (or any dipped pose) standing upright, looking ahead,
        # before the first sweep. Best-effort; never wedge the patrol.
        if reachy is not None:
            try:
                from ..subconscious.service import _look_ahead_upright
                _look_ahead_upright(reachy)
            except Exception:
                log.debug("patrol look-ahead failed (non-fatal)", exc_info=True)

        # M86.3 — automatic body yaw is DISABLED for the duration of the patrol.
        # The SDK constructs ReachyMini with automatic_body_yaw=True (its
        # default), so the daemon AUTO-DERIVES body_yaw from the head pose and
        # OVERRIDES the manual body_yaw the patrol commands via goto_target ->
        # the base never pans (live: body_yaw stuck ~+0.08). Turning it off
        # hands manual control of the base to the patrol so left/right pan
        # actually moves. Best-effort: a missing method / SDK hiccup must never
        # crash the patrol — it just degrades to the pre-fix "head-only" sweep.
        # M24/bug8 — the disable call itself is now made INSIDE the try below so
        # the finally's RESTORE always pairs with it: previously the disable (and
        # the _guard_cadence() env read) sat OUTSIDE the try, so a malformed
        # REACHY_GUARD_* value raised in _guard_cadence() AFTER the disable and
        # the finally never ran, leaving auto body yaw OFF forever.
        detector = _get_guard_detector()

        # M86 gallery — persist every captured frame (+ look-position +
        # detections) to the tmpfs guard-session gallery so the WebUI can scrub
        # back through what the robot saw (the live /guard/stream only holds the
        # single latest frame). Best-effort: a gallery failure must NEVER
        # disturb the patrol, so construction is guarded and the closures below
        # null-check it. ``_gpos`` carries the last commanded look position into
        # ``_capture_frame``; ``_glast`` carries the saved entry id into
        # ``_detect`` so the right sidecar receives the detections (capture and
        # detect are separate phases of one patrol step).
        try:
            from ..guard.gallery import GuardGallery
            gallery = GuardGallery()
            gallery.new_session(time.time())
            log.info("guard gallery session opened at %s", gallery.root)
        except Exception:
            log.debug("guard gallery init failed (non-fatal)", exc_info=True)
            gallery = None
        # Dual-antenna expression (guard-only): left = mic level, right = person CV.
        # Applied on THIS patrol thread (sole motor owner while engaged).
        try:
            from ..guard.antennas import GuardAntennaController
            _guard_ants = GuardAntennaController()
            # Park at half mast immediately (natural patrol rest).
            if reachy is not None:
                try:
                    _guard_ants.apply(reachy)
                except Exception:
                    pass
        except Exception:
            log.debug("guard antennas init failed (non-fatal)", exc_info=True)
            _guard_ants = None
        _gpos = {"body_yaw": None, "head_hint": None}
        # Base-yaw correction gain applied to every body_yaw command. Initial
        # value is the sign-only invert default (REACHY_GUARD_BODY_YAW_INVERT);
        # the camera self-calibration below REPLACES it with a measured
        # sign+magnitude gain when it gets a confident reading. 1.0 = no change.
        _ycal = {"gain": (-1.0 if _guard_body_yaw_inverted() else 1.0)}
        # M99 — also cache the last captured JPEG so the deep-pass closure can
        # send the SAME bytes to the vision endpoint without re-reading from
        # tmpfs (and without re-encoding the frame).
        _glast = {"id": None, "jpeg": None, "last_retention": 0.0}
        # Black-frame heal bookkeeping (see GUARD_BLACK_* above): a run counter so
        # a single fluke frame doesn't trigger a re-acquire, and a monotonic
        # timestamp so re-acquires are throttled.
        _gheal = {"black_run": 0, "last_t": 0.0}
        # Last known camera frame width (px). Used to horizontally mirror the
        # bbox center passed to look_at_image when body-yaw inversion is active,
        # so head twists track in the *same* rotational sense as base yaws
        # (avoids the "head inverse of base" symptom).
        _gframe = {"w": 1280, "h": 720}
        # Previous app-side body yaw — used so the post-stop head scan starts in
        # the SAME rotational direction the torso just panned (not opposite).
        _prev_app_yaw = {"v": None}
        # Sweep extent (rad, abs) for clamping person-centering pans.
        _extent = {"rad": 0.6}

        def _pan_to(body_yaw: float, head_hint, dur: float, *, scan: bool = True) -> None:
            if reachy is None or self._motor_estop.is_set():
                return
            try:
                import math
                # Apply the base-yaw correction gain (camera-calibrated when
                # available; otherwise the invert-only default). The gain carries
                # SIGN (a base that turns the wrong way -> negative gain) and
                # MAGNITUDE (under-rotation -> gain > 1). Clamp the result to the
                # safe command range so a bad gain can never drive the base wild.
                sent_yaw = body_yaw * _ycal["gain"]
                sent_yaw = max(-_PAN_ANGLE_MAX_RAD,
                               min(_PAN_ANGLE_MAX_RAD, sent_yaw))
                # Direction of this pan in APP convention (before gain).
                prev = _prev_app_yaw["v"]
                app_delta = 0.0 if prev is None else (float(body_yaw) - float(prev))
                _prev_app_yaw["v"] = float(body_yaw)
                # Physical / SDK-frame pan direction (after gain). Head commands
                # must use THIS sign — using app_delta alone made head swing
                # opposite the body whenever gain < 0 (the default invert).
                phys_delta = float(app_delta) * float(_ycal["gain"])

                # Pitch for this look (numeric slider = absolute deg; string hint
                # = coarse up/down/level).
                if isinstance(head_hint, (int, float)) and not isinstance(head_hint, bool):
                    pdeg = float(head_hint)
                else:
                    pdeg = self._HEAD_HINT_PITCH_DEG.get(head_hint or "level", 0.0)

                # Head pose yaw is NOT body-relative on this SDK path: yaw=0 keeps
                # the face world-forward while the turntable moves, which LOOKS
                # like head CW / torso CCW. Co-rotation = head yaw tracks the
                # same absolute angle we command on the body (sent_yaw).
                body_yaw_deg = math.degrees(sent_yaw)
                # Stay inside head joint comfort (~±65°) and cable limit vs body.
                body_yaw_deg = max(-60.0, min(60.0, body_yaw_deg))
                head_locked = self._guard_head_pose(
                    pitch_deg=pdeg, yaw_deg=body_yaw_deg)

                log.info(
                    "guard pan -> body_yaw=%.2f (sent=%.2f, gain=%.2f) "
                    "[head yaw=%.1f° co-rotate with body]",
                    body_yaw, sent_yaw, _ycal["gain"], body_yaw_deg)
                # Remember where we're looking so the next capture's gallery
                # sidecar records the angle this frame was shot from (app-side).
                _gpos["body_yaw"] = body_yaw
                _gpos["head_hint"] = head_hint
                # Drive the BASE explicitly via the dedicated SetBodyYawCmd
                # (set_target_body_yaw) — the live robot showed the base NOT
                # moving when body_yaw rode inside the interpolated goto_target
                # task (the daemon appears to ignore the task's body_yaw with
                # automatic_body_yaw off), so command the turntable directly.
                set_yaw = getattr(reachy, "set_target_body_yaw", None)
                if callable(set_yaw):
                    try:
                        set_yaw(sent_yaw)
                    except Exception:
                        log.debug("set_target_body_yaw failed (non-fatal)",
                                  exc_info=True)
                # Duration: prefer optional guard.settings.torso_pan_time_s; else
                # the patrol's settle/move duration (never a hard-coded 90s).
                torso_dur = float(dur) if (dur and float(dur) > 0) else 2.0
                try:
                    from ..guard import settings as _gs
                    if hasattr(_gs, "torso_pan_time_s"):
                        torso_dur = float(_gs.torso_pan_time_s())
                except Exception:
                    pass
                torso_dur = max(0.3, min(torso_dur, 30.0))  # sane bounds
                if head_locked is not None:
                    reachy.goto_target(
                        head=head_locked, body_yaw=sent_yaw, duration=torso_dur)
                else:
                    reachy.goto_target(body_yaw=sent_yaw, duration=torso_dur)

                # === At-stop head scan (optional — skipped for person-centering) ===
                # Default OFF (n_sweeps=0): co-rotate already faces the pan
                # direction; extra left/right head thrashing read as aggressive
                # (operator 2026-07-12). Opt in via guard.settings if desired.
                # Excursions are around the body-facing absolute yaw, in the
                # SAME physical direction the torso just moved (phys_delta).
                if scan:
                    try:
                        from ..guard import settings as _gs
                        n_sweeps = 0
                        head_total = max(2.5, min(6.0, torso_dur * 1.2))
                        if hasattr(_gs, "head_sweeps_per_stop"):
                            n_sweeps = int(_gs.head_sweeps_per_stop())
                        if hasattr(_gs, "head_sweep_time_s"):
                            head_total = float(_gs.head_sweep_time_s())
                        HEAD_YAW_EXT_DEG = 12.0  # smaller excursion if re-enabled
                        if abs(phys_delta) < 1e-9:
                            sweep_dir = 1.0
                        else:
                            sweep_dir = 1.0 if phys_delta > 0 else -1.0
                        # Absolute head yaws (same frame as body_yaw_deg).
                        first_deg = max(-60.0, min(60.0,
                            body_yaw_deg + sweep_dir * HEAD_YAW_EXT_DEG))
                        second_deg = max(-60.0, min(60.0,
                            body_yaw_deg - sweep_dir * HEAD_YAW_EXT_DEG))
                        head_first = self._guard_head_pose(
                            pitch_deg=pdeg, yaw_deg=first_deg)
                        head_second = self._guard_head_pose(
                            pitch_deg=pdeg, yaw_deg=second_deg)
                        head_neutral = self._guard_head_pose(
                            pitch_deg=pdeg, yaw_deg=body_yaw_deg)

                        if (n_sweeps > 0 and head_total > 0
                                and head_first is not None
                                and head_second is not None):
                            per_half = head_total / (n_sweeps * 2.0)
                            for i in range(n_sweeps):
                                log.info(
                                    "guard patrol head sweep %d/%d -> %+.1f deg "
                                    "(body_face=%.1f°, phys_dir=%+.0f)",
                                    i + 1, n_sweeps, first_deg, body_yaw_deg,
                                    sweep_dir)
                                reachy.goto_target(
                                    head=head_first, body_yaw=sent_yaw,
                                    duration=per_half)
                                log.info(
                                    "guard patrol head sweep %d/%d -> %+.1f deg "
                                    "(body_face=%.1f°)",
                                    i + 1, n_sweeps, second_deg, body_yaw_deg)
                                reachy.goto_target(
                                    head=head_second, body_yaw=sent_yaw,
                                    duration=per_half)
                            if head_neutral is not None:
                                reachy.goto_target(
                                    head=head_neutral, body_yaw=sent_yaw,
                                    duration=min(1.0, per_half))
                    except Exception:
                        log.debug("guard head sweep sequence failed (non-fatal)",
                                  exc_info=True)

                # DIAGNOSTIC (panorama bug): after the move settles, read the
                # robot back to see whether the base actually rotated. The SDK has
                # NO get_current_body_yaw and get_current_joint_positions returns
                # only the HEAD/antenna joints (the base yaw is NOT among them), so
                # we derive the head pose's world yaw from get_current_head_pose
                # (4x4) as the best available proxy and log the raw head joints
                # alongside. Best-effort; cheap client RPCs, never a motor command.
                try:
                    import numpy as _np
                    head_yaw = None
                    try:
                        pose_now = _np.asarray(reachy.get_current_head_pose())
                        if pose_now.shape == (4, 4):
                            head_yaw = float(_np.arctan2(pose_now[1, 0],
                                                         pose_now[0, 0]))
                    except Exception:
                        head_yaw = None
                    heads, _ant = reachy.get_current_joint_positions()
                    log.info(
                        "guard pan readback: commanded_body_yaw=%.3f "
                        "head_pose_yaw=%s head_joints=%s",
                        body_yaw,
                        ("%.3f" % head_yaw) if head_yaw is not None else "n/a",
                        [round(h, 3) for h in heads] if heads else "n/a")
                except Exception:
                    log.debug("guard pan readback failed (non-fatal)",
                              exc_info=True)
            except Exception:
                log.debug("guard pan_to failed (non-fatal)", exc_info=True)

        def _maybe_heal_black(frame) -> None:
            """Self-heal a stalled camera. A short RUN of near-black frames (mean
            brightness below GUARD_BLACK_MEAN — far under a merely-dark night
            room) means the pipeline died, so re-acquire daemon media (throttled)
            to restart it. Best-effort; never raises. Called on every grab so an
            unattended guard recovers a dead camera on its own."""
            try:
                import numpy as np
                mean = 0.0 if frame is None else float(np.asarray(frame).mean())
            except Exception:
                return
            run, last_t, do_heal = _guard_black_heal_decision(
                mean, _gheal["black_run"], _gheal["last_t"], time.monotonic())
            _gheal["black_run"] = run
            _gheal["last_t"] = last_t
            if not do_heal:
                return
            log.warning("guard: %d consecutive near-black frames (mean=%.1f) — "
                        "re-acquiring camera media to heal the pipeline",
                        run, mean)
            try:
                from ..subconscious.service import hold_media, reset_media_hold
                reset_media_hold()
                hold_media(5.0)               # POST /api/media/acquire; never raises
            except Exception:
                log.debug("guard camera heal re-acquire failed", exc_info=True)

        def _grab_frame():
            """Grab one BGR frame (or None). Runs the black-frame heal check so
            EVERY read — capture or stream refresh — feeds pipeline recovery."""
            if reachy is None:
                return None
            try:
                frame = reachy.media.get_frame()
            except Exception:
                log.debug("guard get_frame failed (non-fatal)", exc_info=True)
                return None
            _maybe_heal_black(frame)
            if frame is not None:
                try:
                    _gframe["w"] = int(frame.shape[1])
                    _gframe["h"] = int(frame.shape[0])
                except Exception:
                    pass
            return frame

        def _capture_frame():
            """Grab a BGR frame, publish it to the live contract AND the durable
            gallery, return it. Called once per pan (detection cadence)."""
            frame = _grab_frame()
            if frame is None:
                return None
            try:
                import cv2
                ok, buf = cv2.imencode(".jpg", frame)
                if ok:
                    jpeg = buf.tobytes()
                    self._publish_camera_frame(jpeg)
                    _glast["jpeg"] = jpeg  # M99 — deep pass reuses these bytes
                    # Also persist this frame (at the current look position) to
                    # the durable gallery — same bytes, no re-encode.
                    if gallery is not None:
                        _glast["id"] = gallery.save(
                            jpeg,
                            ts=time.time(),
                            body_yaw=_gpos["body_yaw"],
                            head_hint=_gpos["head_hint"],
                        )
                        # M100 — run the full detection-aware retention sweep
                        # (age + disk, never pinned / not-yet-analyzed) at most
                        # once a minute; save() itself only enforces the cheap
                        # per-frame count/disk backstop.
                        now_t = time.time()
                        if now_t - _glast["last_retention"] >= 60.0:
                            _glast["last_retention"] = now_t
                            try:
                                gallery.sweep_retention()
                            except Exception:
                                log.debug("guard gallery retention sweep failed "
                                          "(non-fatal)", exc_info=True)
            except Exception:
                log.debug("guard frame publish failed (non-fatal)", exc_info=True)
            return frame

        def _publish_stream_frame() -> None:
            """Refresh ONLY the live camera contract (no gallery save, no detect)
            so the MJPEG stream stays fluid between pans. Same patrol thread as
            _capture_frame — no new camera-reader concurrency."""
            frame = _grab_frame()
            if frame is None:
                return
            try:
                import cv2
                ok, buf = cv2.imencode(".jpg", frame)
                if ok:
                    self._publish_camera_frame(buf.tobytes())
            except Exception:
                log.debug("guard stream refresh failed (non-fatal)", exc_info=True)

        _label_blacklist = _guard_label_blacklist()

        def _detect(frame):
            if frame is None:
                return []
            try:
                # Always deep_scan on patrol captures. Haar alone often misses
                # people (profile, distance, partial body); YOLO only ran when
                # Haar hit first, so gallery frames could look occupied while
                # detections stayed empty. Patrol cadence is slow (~settle +
                # pan_interval), so paying ~2–3s for YOLOv8n per look is fine.
                # TieredDetector still degrades to Haar-only if YOLO is unavailable.
                dets = detector.detect(frame, deep_scan=True)
            except Exception:
                log.debug("guard detect failed (non-fatal)", exc_info=True)
                return []
            # Issue #43 — record every label in the gallery first, then drop
            # announce/lock-on labels. A real cat stays in the evidence store;
            # face boxes stay available for pitch centering.
            try:
                dets = _annotate_then_filter_detections(
                    dets, gallery=gallery, eid=_glast["id"],
                    blacklist=_label_blacklist)
            except Exception:
                log.debug("guard gallery annotate failed (non-fatal)", exc_info=True)
                dets = _filter_alert_detections(dets, _label_blacklist)
            # Right antenna: step up on person, down when clear (2–3 hits → full).
            if _guard_ants is not None and not self._motor_estop.is_set():
                try:
                    from ..guard.antennas import detections_include_person
                    if _guard_ants.note_person(detections_include_person(dets)):
                        _guard_ants.apply(reachy)
                except Exception:
                    log.debug("guard antenna CV update failed (non-fatal)",
                              exc_info=True)
            return dets

        def _center_on_target(det, *, steps: int = 3) -> None:
            """Closed-loop body+head nudges until the target is near center.

            ``_track`` does one look-at + pan; we re-detect between steps so
            the motion follows the live bbox (person or animal). Best-effort.
            """
            if reachy is None or det is None:
                return
            try:
                from ..guard.patrol import same_track_label
                want = str(getattr(det, "label", "") or "")
                current = det
                for i in range(max(1, int(steps))):
                    try:
                        _track(current)
                    except Exception:
                        pass
                    x, y, w, h = getattr(current, "bbox", (0, 0, 1, 1))
                    fw = float(_gframe.get("w") or 1280)
                    cx = float(x) + float(w) / 2.0
                    offset = (cx / max(fw, 1.0)) - 0.5
                    if abs(offset) < 0.05:
                        log.info(
                            "guard center-on-target: step %d centered %r (off=%.2f)",
                            i + 1, want, offset)
                        break
                    frame = _capture_frame()
                    dets = _detect(frame) if frame is not None else []
                    matches = [
                        d for d in (dets or [])
                        if same_track_label(want, getattr(d, "label", None))
                    ]
                    if not matches:
                        break
                    current = max(
                        matches,
                        key=lambda d: (
                            (getattr(d, "bbox", (0, 0, 0, 0))[2] or 0)
                            * (getattr(d, "bbox", (0, 0, 0, 0))[3] or 0)
                        ),
                    )
            except Exception:
                log.debug("guard center-on-target failed (non-fatal)",
                          exc_info=True)

        def _on_target_lockon(detections) -> None:
            """Once per lock-on: center body/head on the target.

            Person *and* animals (dog/cat/…) — detection used to badge-lock
            animals but skip the body follow, so Guard kept sweeping.
            Antenna flourish stays person-only.
            """
            if reachy is None or self._motor_estop.is_set():
                return
            try:
                dets = [d for d in (detections or []) if d is not None]
                if dets:
                    best = max(
                        dets,
                        key=lambda d: (
                            (getattr(d, "bbox", (0, 0, 0, 0))[2] or 0)
                            * (getattr(d, "bbox", (0, 0, 0, 0))[3] or 0)
                        ),
                    )
                    _center_on_target(best, steps=2)
                from ..guard.antennas import detections_include_person
                if detections_include_person(dets) and _guard_ants is not None \
                        and not self._motor_estop.is_set():
                    _guard_ants.flourish_lockon(
                        reachy, sleep=time.sleep, cycles=1, half_s=0.35)
            except Exception:
                log.debug("guard lock-on gesture failed (non-fatal)",
                          exc_info=True)

        def _deep_pass(detections):
            """M99 — run the LLM-vision deep pass on the last captured frame and
            write the detector+LLM CONSENSUS to that frame's gallery sidecar.

            Best-effort + fully failure-isolated: the patrol's PatrolController
            already budgets + gates this (it only calls us when the endpoint is
            configured-worthy and budget remains), and wraps the call so any
            raise here NEVER disturbs the M98 alarm / alert / expression that
            fires in _on_detection. We additionally swallow everything here.

            Consensus semantics (see guard.gallery): the detector's labels are
            stored under `_yolo`; if the LLM returns a verdict it TRUMPS the
            detector (replaces `detections`) and the frame is `verified` (>=1
            shared label) or `disputed` (no overlap). If the deep pass yields no
            verdict (endpoint unconfigured / error / unparseable) the frame is
            stamped `preliminary` and the detector's detections are kept."""
            if gallery is None or not _glast.get("id"):
                return None
            jpeg = _glast.get("jpeg")
            if not jpeg:
                return None
            client = _get_guard_vision_llm()
            if client is None:
                return None
            try:
                yolo_dicts = [_det_to_dict(d) for d in detections]
                verdict = client.verify(jpeg)  # None when unconfigured / failed
                llm_labels = verdict.labels if verdict is not None else None
                llm_desc = verdict.description if verdict is not None else ""
                gallery.annotate_consensus(
                    _glast["id"],
                    yolo_detections=yolo_dicts,
                    llm_labels=llm_labels,
                    llm_description=llm_desc,
                )
                return verdict
            except Exception:
                log.debug("guard deep pass failed (non-fatal)", exc_info=True)
                return None

        def _announce(text: str) -> None:
            # TTS-ONLY (no body primitive): the subconscious speaks but does not
            # move motors while the patrol thread is the motor driver.
            try:
                self._enqueue_announce_desire(
                    text, reason="guard", with_primitive=False,
                )
            except Exception:
                log.debug("guard announce failed (non-fatal)", exc_info=True)

        def _track(det) -> None:
            """Keep the lock-on target in frame: head look-at + body nudge.

            Automatic body yaw is OFF during patrol, so look_at_image alone
            only twitches the Stewart head and the turntable keeps sweeping.
            A small clamped pan (same sense as look-at / center-on-target)
            is what actually holds a dog or person.
            """
            if reachy is None or det is None or self._motor_estop.is_set():
                return
            try:
                x, y, w, h = det.bbox
                fw = float(_gframe.get("w") or 1280)
                cx = float(x) + float(w) / 2.0
                cy = float(y) + float(h) / 2.0
                look_x = cx
                if _guard_body_yaw_inverted():
                    look_x = fw - cx
                try:
                    reachy.look_at_image(look_x, cy)
                except Exception:
                    log.debug("guard track look_at_image failed (non-fatal)",
                              exc_info=True)
                if fw <= 1:
                    return
                offset = (cx / fw) - 0.5
                if abs(offset) < 0.05:
                    return
                app_yaw = float(_gpos.get("body_yaw") or 0.0)
                app_step = max(-0.14, min(0.14, -offset * 0.35))
                ext = float(_extent.get("rad") or 0.6)
                new_app = max(-ext, min(ext, app_yaw + app_step))
                _pan_to(new_app, _gpos.get("head_hint") or "level",
                        0.7, scan=False)
            except Exception:
                log.debug("guard track failed (non-fatal)", exc_info=True)

        def _play_primitive(name: str) -> None:
            # Idle expression between patrol moves: enqueue a MotionDesire for
            # the subconscious (motor owner) to play. NOTE (M86.2): while guard
            # is engaged the subconscious is motor-PAUSED, so this carries no
            # announce_text and therefore executes as a no-op (the patrol thread
            # is the genuine sole motor driver; we no longer let a subconscious
            # primitive move during a patrol). The enqueue is kept harmless +
            # cheap so PatrolController's contract is unchanged; the idle
            # expression simply doesn't render while paused. The pan/track moves
            # this thread issues directly remain the only motion in guard mode.
            try:
                self.queue.enqueue(MotionDesire(
                    source="reaction", intent="calm", prosody="calm",
                    intensity=0.3, duration_hint_s=1.0, interruptible=True,
                    primitives=[name],
                ))
            except Exception:
                log.debug("guard play_primitive failed (non-fatal)", exc_info=True)

        def _reset_head_to_neutral() -> None:
            # Reset head to neutral (level, center) after guard expression.
            # Avoids the "head facing down" problem when expressions end.
            try:
                pose = self._guard_head_pose_for_hint("level")
                _pan_to(0.0, pose, 1.0)
            except Exception:
                log.debug("reset head to neutral failed (non-fatal)", exc_info=True)

        def _center_to_neutral() -> None:
            # "Stand up straight": square the robot to a clean neutral posture —
            # head UP, antennas raised slightly, facing FORWARD (body_yaw 0) — as
            # the sweep crosses centre, before any further patrol motion. Runs on
            # the patrol thread (sole motor driver in guard), so it's race-free
            # with the pan/track moves. The head-up amount + antenna angle are
            # operator-tunable (guard.settings, read live each call so a
            # dashboard tweak lands on the next centre). Best-effort: never wedge
            # the patrol.
            if reachy is None:
                return
            try:
                from ..guard import settings as _gs
                head_up = _gs.neutral_head_up()        # pitch degrees (0 = level)
                antenna_angle = _gs.neutral_antenna_angle()  # splay magnitude (rad)
            except Exception:
                head_up, antenna_angle = 0.0, 0.1745
            try:
                # Head (pitch up / level) + symmetric antenna splay [-a, +a] +
                # facing forward (yaw 0), in one atomic goto_target.
                pose = self._guard_head_pose_up(head_up)
                _kw = {"head": pose, "body_yaw": 0.0, "duration": 1.0}
                try:
                    from ..behaviours import antenna as antenna_mod
                    if antenna_mod.allow_writes():
                        _kw["antennas"] = [-antenna_angle, antenna_angle]
                except Exception:
                    pass
                reachy.goto_target(**_kw)
            except Exception:
                log.debug("guard center-to-neutral failed (non-fatal)",
                          exc_info=True)

        def _trigger_light_alarm() -> None:
            # M98 — fire the whole-house intruder light alarm on a person/body
            # lock-on (alongside the announce + emotion above). Flag-gated
            # DEFAULT OFF (REACHY_GUARD_LIGHT_ALARM); ships dark. Best-effort +
            # failure-isolated: light_alarm.trigger_alarm launches the strobe on
            # its OWN daemon thread and returns immediately, so this never blocks
            # the patrol loop, and any HA error inside is swallowed there. The
            # strobe runs only WHILE guard stays engaged (and the patrol isn't
            # stopping) — should_continue is polled before each flip so a guard
            # disengage / sleep / e-stop ends the strobe promptly, then restores.
            try:
                from ..integrations import ha_client
                from ..guard import light_alarm

                # Capture the CURRENT light state from HA *before* we trigger
                # any changes in the pulsating/strobe sequence. We snapshot
                # exactly at detection/lock-on time and pass it through so
                # restore (on timeout or guard end) puts lights back to the
                # pre-alarm levels/state.
                lights_snapshot = None
                try:
                    rsp = ha_client.get_states()
                    if rsp.get("ok"):
                        lights_snapshot = light_alarm.enumerate_lights(
                            rsp.get("data") or [])
                except Exception:
                    log.debug("light alarm: pre-trigger state capture failed (will let alarm do its own)",
                              exc_info=True)

                light_alarm.trigger_alarm(
                    should_continue=lambda: (
                        self._guard_mode_active
                        and not self._guard_stop.is_set()
                        and not self._stop.is_set()
                    ),
                    pre_captured_lights=lights_snapshot,
                )
            except Exception:
                log.debug("guard light alarm trigger failed (non-fatal)",
                          exc_info=True)

        def _burst_capture_and_annotate(detections) -> None:
            # M103 — one burst frame: reuse the EXISTING gallery capture path
            # (_capture_frame saves the JPEG + sets _glast["id"]) and then
            # annotate THAT frame with the triggering detection's labels, so the
            # frame carries a detection and M100's detection-aware retention
            # KEEPS it (an annotated, non-empty-detections frame HAS a
            # detection). We annotate with the lock-on detections directly rather
            # than re-running the detector each tick — the burst documents the
            # SAME event the patrol locked onto, and re-detecting here would
            # open a second motor/camera consumer cadence off the patrol thread.
            # Best-effort: the gallery is the only side effect and is itself
            # no-raise; anything else is swallowed so a burst tick can never
            # wedge the daemon thread (and run_burst_capture swallows too).
            frame = _capture_frame()
            # Snapshot the gallery id immediately after capture — _capture_frame
            # sets _glast["id"] as a side-effect, but the patrol thread may
            # overwrite it before we reach the annotate call.
            burst_id = _glast.get("id")
            if frame is None or burst_id is None:
                return
            if gallery is not None:
                try:
                    gallery.annotate(burst_id, [_det_to_dict(d) for d in detections])
                except Exception:
                    log.debug("guard burst annotate failed (non-fatal)",
                              exc_info=True)

        def _start_burst_capture(detections) -> None:
            # M103 — fire the capture burst on a daemon thread on a person/body
            # lock-on (alongside the announce + emotion + M98 alarm above). The
            # flag is DEFAULT ON (a security event should be richly documented);
            # only an explicit falsey REACHY_GUARD_BURST_CAPTURE restores the
            # historical single-capture-per-lock-on behaviour. Best-effort +
            # failure-isolated: trigger_burst_capture spawns its OWN daemon
            # thread and returns immediately, so this never blocks the patrol;
            # the burst runs only WHILE guard stays engaged (and the patrol isn't
            # stopping) — should_continue is polled before each frame so a guard
            # disengage / sleep / e-stop ends the burst promptly.
            try:
                from ..guard import patrol as _patrol
                _patrol.trigger_burst_capture(
                    _burst_capture_and_annotate,
                    detections,
                    should_continue=lambda: (
                        self._guard_mode_active
                        and not self._guard_stop.is_set()
                        and not self._stop.is_set()
                    ),
                )
            except Exception:
                log.debug("guard burst capture trigger failed (non-fatal)",
                          exc_info=True)

        def _play_guard_emotion(name: str) -> None:
            # Intruder-alert expression: play a named emotion DIRECTLY on the
            # shared robot handle. Unlike _play_primitive (which enqueues for the
            # motor-paused subconscious and so no-ops in guard), this runs on the
            # patrol thread — the SOLE motor driver while guard is engaged — so a
            # single writer issues it; race-free by the same invariant as the
            # pan/track moves this thread already makes. Best-effort: a missing
            # primitive name or a play hiccup must never wedge the patrol.
            if reachy is None:
                return
            try:
                from ..expression.primitives import PrimitiveRegistry
                from ..subconscious.motion_executor import build_move
                prim = PrimitiveRegistry().get(name)
                kind = prim.kind if prim is not None else "emotion"
                move = build_move(name, kind)
                try:
                    from ..expression.animation_audio import play_sound_for
                    _sound = play_sound_for(name, context="guard_detect")
                except Exception:
                    _sound = True
                try:
                    reachy.play_move(move, sound=_sound)
                except TypeError:
                    reachy.play_move(move)
                # After emotion finishes, sleep so the pose settles.
                time.sleep(2.0)
                # Activity diary: record the guard emotion + head end-state +
                # whether sidecar SFX was enabled for this play. Best-effort.
                try:
                    from ..behaviours.activity_diary import log_activity
                    log_activity(primitive=name, kind=kind, mode="guard",
                                 source="guard", intent="alert",
                                 sound_played=bool(_sound))
                except Exception:
                    log.debug("guard diary log failed (non-fatal)", exc_info=True)
                # Then reset head to neutral.
                _reset_head_to_neutral()
            except Exception:
                log.debug("guard alert emotion %r failed (non-fatal)", name,
                          exc_info=True)

        # M86.3 — everything from here is wrapped so automatic body yaw is
        # RESTORED on EVERY exit path (controller-build failure, normal stop,
        # sleep/stop teardown, or an unexpected error). A normal wake afterwards
        # must behave exactly as before — conversation + expression motion rely
        # on auto body yaw being on.
        # Ensure finally can always reference antennas even if setup aborts early.
        if "_guard_ants" not in locals():
            _guard_ants = None
        try:
            # M24/bug8 — read the cadence env FIRST, INSIDE the try. A malformed
            # REACHY_GUARD_SETTLE_S/REACHY_GUARD_BASE_DELAY_S raises ValueError
            # here; doing it before the disable (and inside the try) means we
            # never leave auto body yaw OFF on a bad env — we just abort the
            # patrol and the finally restores (a harmless re-enable).
            settle_s, base_delay = _guard_cadence()
            # M86.3 — DISABLE automatic body yaw for the duration of the patrol
            # (see the block comment above). First motor command; paired with the
            # finally's restore below.
            self._guard_yaw_restore_pending = True
            self._set_automatic_body_yaw(reachy, False)
            # Vacation mode: when guard-on-boot is set (or REACHY_GUARD_CONTINUOUS=1),
            # scan CONTINUOUSLY at base cadence instead of the "bored guard"
            # exponential backoff (which relaxes toward once/day) — an active
            # sentry must keep sweeping. A huge brisk window means the backoff
            # exponent never climbs, so every position is revisited on the base
            # cadence indefinitely. Default (casual alexa guard) keeps the backoff.
            try:
                from ..guard import boot as _guard_boot
                _continuous = (_guard_boot.enabled()
                               or os.environ.get("REACHY_GUARD_CONTINUOUS", "") == "1")
            except Exception:
                _continuous = False
            _brisk_len = 10 ** 9 if _continuous else None
            # Operator controls (persistent, dashboard-tunable): the ACTUAL pause
            # between pans, the expression-on-detection toggle + eligible pool +
            # order, and stand-up-straight centring. Read fresh each engage so a
            # dashboard change takes effect on the next patrol. Best-effort: a
            # broken read must never abort the patrol — fall back to defaults.
            try:
                from ..guard import settings as _gs
                _pan_interval = _gs.pan_interval_s()
                _pan_angle_deg = _gs.pan_angle_deg()
                _express = _gs.express_on_detection()
                _express_emotions = _gs.express_emotions()
                _express_order = _gs.express_order()
                _stand_straight = _gs.stand_up_straight()
                # Optional announce knobs (may be absent on older settings modules).
                _announce_on_det = bool(getattr(
                    _gs, "announce_on_detection", lambda: True)())
                _announce_text = str(getattr(
                    _gs, "detection_announce_text",
                    lambda: "Intruder detected, notifying owner of intrusion, uploading images")()
                    or "Intruder detected, notifying owner of intrusion, uploading images")
            except Exception:
                log.debug("guard settings read failed; using defaults",
                          exc_info=True)
                _pan_interval, _pan_angle_deg, _express = 60.0, 34.0, True
                _express_emotions, _express_order = list(DEFAULT_ALERT_EMOTIONS), "random"
                _stand_straight = True
                _announce_on_det = True
                _announce_text = "Intruder detected, notifying owner of intrusion, uploading images"
            # The configured pause IS the patrol's base inter-move cadence; the
            # configured angle is the sweep's yaw extent each side of centre.
            base_delay = _pan_interval
            _sweep_plan = build_sweep_plan(yaw_extent=math.radians(_pan_angle_deg))
            try:
                _extent["rad"] = max(
                    (abs(float(p[0])) for p in _sweep_plan), default=0.6)
            except Exception:
                _extent["rad"] = math.radians(_pan_angle_deg)
            # M99 — deep-pass budget per sweep (env, default 3; <=0 disables the
            # deep pass) and the worthiness predicate that defers 'quiet'-only
            # frames (a parked car) — both read fresh on each engage.
            try:
                _deep_pass_budget = int(
                    os.environ.get("REACHY_VISION_DEEPPASS_PER_SWEEP", "3"))
            except (TypeError, ValueError):
                _deep_pass_budget = 3
            from ..guard.vision import is_deep_pass_candidate as _guard_is_deep_pass_worthy
            log.info("guard patrol cadence: settle=%.1fs pan_interval=%.1fs "
                     "pan_angle=%.0f° continuous=%s express=%s order=%s stand_straight=%s",
                     settle_s, base_delay, _pan_angle_deg, _continuous, _express,
                     _express_order, _stand_straight)
            try:
                controller = PatrolController(
                    pan_to=_pan_to,
                    capture_frame=_capture_frame,
                    detect=_detect,
                    announce=_announce,
                    track=_track,
                    play_primitive=_play_primitive,
                    play_emotion=_play_guard_emotion,
                    sleep=time.sleep,
                    now=time.monotonic,
                    sweep_plan=_sweep_plan,
                    settle_s=settle_s,
                    base_delay=base_delay,
                    brisk_sweep_len=_brisk_len,
                    # On a detection the patrol announces + head-tracks the
                    # person; it returns to panning after lost-timeout without a
                    # match, or after track_max_s even if still visible (so a
                    # person in frame cannot freeze the sweep forever).
                    track_lost_timeout_s=float(
                        os.environ.get("REACHY_GUARD_TRACK_TIMEOUT_S", "30")),
                    # Hold the target for a few minutes, not 20s — a dog/person
                    # still in frame should stay locked, not resume sweeping.
                    track_max_s=float(
                        os.environ.get("REACHY_GUARD_TRACK_MAX_S", "180")),
                    track_poll_s=float(
                        os.environ.get("REACHY_GUARD_TRACK_POLL_S", "2")),
                    track_return_announce="All clear. Returning to patrol.",
                    idle_primitive="attentive1",
                    # First lock-on (person or animal): center body/head on
                    # them, then antenna flourish if a person.
                    on_lock_on=_on_target_lockon,
                    # Operator controls (guard.settings).
                    alert_emotions=_express_emotions,
                    express_on_detection=_express,
                    express_order=_express_order,
                    stand_up_straight=_stand_straight,
                    announce_on_detection=_announce_on_det,
                    alert_text=_announce_text,
                    center_to_neutral=_center_to_neutral,
                    # M98 — intruder light alarm (flag-gated, default OFF; ships
                    # dark). Fired once per lock-on, in parallel with the alert
                    # announce + emotion. trigger_alarm itself is a no-op unless
                    # REACHY_GUARD_LIGHT_ALARM is set, so this is byte-for-byte
                    # inert until the operator flips the flag live.
                    trigger_light_alarm=_trigger_light_alarm,
                    # M103 — detection burst-capture (rich event record). On a
                    # lock-on, capture a frame every REACHY_GUARD_BURST_INTERVAL_S
                    # for up to REACHY_GUARD_BURST_MAX_S, each saved via the same
                    # gallery path AND annotated with the triggering detection's
                    # labels so M100 retention keeps them. Runs on its own daemon
                    # thread (off the patrol/alarm hot path), debounced to one
                    # burst per lock-on. DEFAULT ON (REACHY_GUARD_BURST_CAPTURE);
                    # a falsey value restores the single-capture-per-lock-on
                    # behaviour byte-for-byte.
                    start_burst_capture=_start_burst_capture,
                    # M99 — guard vision DEEP PASS (user-provided LLM endpoint).
                    # deep_pass writes the detector+LLM consensus to the gallery
                    # sidecar; is_deep_pass_worthy defers 'quiet'-only frames (a
                    # parked car) per guard.vision.gate_ignore_labels; the budget
                    # caps deep passes per sweep (env, default 3). The closure is
                    # inert until the endpoint is configured + the enable toggle
                    # is on — DEFAULT UNCONFIGURED, so this is byte-for-byte
                    # detector-only until the operator opts in.
                    deep_pass=_deep_pass,
                    is_deep_pass_worthy=_guard_is_deep_pass_worthy,
                    deep_pass_per_sweep=_deep_pass_budget,
                    # M102 — consume WebUI manual pan requests (left/right/center)
                    # at the top of each sweep step and steer the sweep to the
                    # matching extreme/centre cooperatively. The contract is
                    # written by POST /guard/pan; reading it here is the patrol's
                    # only manual-pan surface (no second motor owner).
                    consume_pan_request=live_contracts.consume_pan_request,
                    consume_look_at_request=live_contracts.consume_look_at_request,
                    on_look_at=self._look_at_patrol_oneshot,
                    # Patrol on/off toggle (WebUI guard controls). Read the
                    # sticky flag each sweep step: when OFF the patrol holds
                    # position (still watches + honours manual pan) instead of
                    # auto-panning. Absent flag => ON, so default behaviour is
                    # unchanged. Reading it here is cooperative (no motor owner).
                    patrol_enabled_get=live_contracts.read_patrol_enabled,
                    # Head-pitch override (WebUI head-pitch slider). Read the
                    # sticky pitch each sweep step; when set the patrol applies it
                    # as the head pose on every pan (a numeric head hint, built
                    # into a real create_head_pose by _guard_head_pose_for_hint)
                    # instead of the sweep's coarse up/down cue. None => sweep
                    # controls the head, unchanged. Cooperative (no motor owner).
                    head_pitch_get=live_contracts.read_head_pitch,
                )
            except Exception:
                log.exception("guard patrol controller build failed; aborting patrol")
                return

            # Camera closed-loop base-yaw calibration. The base has no position
            # readback, so we measure the realized rotation from the camera and
            # set _ycal['gain'] (sign+magnitude). Head held FLAT during the sweep
            # so only the base motion shifts the scene. Best-effort: a
            # low-confidence / under-rotating base keeps the invert-default gain
            # and logs why (likely a hardware/daemon fault, not a software fix).
            if _guard_base_calibrate_enabled() and reachy is not None:
                try:
                    from ..guard import base_calibration as _bcal
                    fx = float(os.environ.get("REACHY_GUARD_CAMERA_FX",
                                              _bcal.DEFAULT_FX))
                    flat = self._guard_head_pose_up(0.0)
                    _set_yaw = getattr(reachy, "set_target_body_yaw", None)
                    _samples = []
                    for _cy in (-0.5, -0.25, 0.0, 0.25, 0.5):
                        try:
                            if callable(_set_yaw):
                                _set_yaw(_cy)
                            reachy.goto_target(head=flat, body_yaw=_cy,
                                               duration=0.6)
                        except Exception:
                            log.debug("calib step command failed", exc_info=True)
                        time.sleep(0.8)
                        _samples.append((_cy, _grab_frame()))
                    _gain, _diag = _bcal.calibrate(_samples, fx)
                    if _gain is not None:
                        _ycal["gain"] = _gain
                        log.info("guard base calibration: gain=%.2f (base realized "
                                 "%.0f%% of command, fx=%.0f, %d/%d steps used)",
                                 _gain,
                                 (_diag.get("realized_fraction") or 0.0) * 100.0,
                                 fx, _diag.get("n_used", 0),
                                 _diag.get("n_total", 0))
                    else:
                        log.warning("guard base calibration INCONCLUSIVE: %s "
                                    "(keeping gain=%.2f)",
                                    _diag.get("reason", "?"), _ycal["gain"])
                except Exception:
                    log.debug("guard base calibration failed (non-fatal)",
                              exc_info=True)

            # M101 — idle vision-backfill throttle. We fire the LLM idle pass
            # (deep-pass backfill + burst summaries) only once per N idle waits
            # so it nibbles the archive instead of hammering the endpoint; the
            # counter lives with the patrol loop and resets on each (re)engage.
            _idle_tick = 0
            while self._guard_mode_active and not self._guard_stop.is_set() \
                    and not self._stop.is_set():
                try:
                    controller.step()
                except Exception:
                    log.exception("guard patrol step raised; continuing")
                # Publish any lock-on transition this step produced so the WebUI
                # "locked on" badge follows the patrol (no-op when unchanged).
                self._publish_guard_lockon(controller)
                # M101 — when CAUGHT UP (the step did not enter/stay in tracking,
                # i.e. no fresh detection is pending) re-run the deep-pass endpoint
                # over preliminary/negative frames + summarise burst sequences.
                # Throttled, endpoint-gated and fully failure-isolated inside the
                # hook, so it is byte-for-byte inert until the M99 endpoint is
                # configured and never disturbs the patrol cadence.
                _idle_tick += 1
                if not controller.tracking \
                        and _idle_tick % _GUARD_IDLE_VISION_EVERY == 0:
                    self._guard_idle_vision_pass(gallery)
                # Sleep the controller's current backoff delay between steps, but
                # wake promptly on stop so exit/sleep doesn't wait out a long
                # idled-down delay (which can be up to a day). We wait in short
                # GUARD_STREAM_PERIOD_S chunks and refresh the live stream between
                # them so the MJPEG view stays fluid instead of stepping once per
                # sweep (same thread = no new camera-reader concurrency).
                try:
                    # Prefer sleep_after_step: short poll while tracking, backoff
                    # while sweeping (do NOT use base_delay for lock-on).
                    delay = float(controller.sleep_after_step())
                except Exception:
                    try:
                        delay = float(controller.delay)
                    except Exception:
                        delay = 2.0
                stop_now = False
                deadline = time.monotonic() + delay
                # Mirror the outer loop's stop conditions so the wait can never
                # outlive an exit signalled via _guard_mode_active/_stop (not just
                # _guard_stop) — guarantees termination regardless of which flag
                # ends the patrol.
                # Also cut the wait short when WebUI queues a manual pan
                # (POST /guard/pan): otherwise pan_interval (often 60s+) makes
                # the buttons feel dead even though the contract was written.
                while self._guard_mode_active and not self._stop.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        if live_contracts.read_pan_request() is not None:
                            log.info(
                                "guard patrol: manual pan pending — waking step now"
                            )
                            break
                    except Exception:
                        log.debug(
                            "guard patrol: pan-request peek failed (non-fatal)",
                            exc_info=True,
                        )
                    if self._guard_stop.wait(min(GUARD_STREAM_PERIOD_S, remaining)):
                        stop_now = True
                        break
                    _publish_stream_frame()
                    # Left antenna: mic level, ≤1 Hz, only when level delta moves.
                    # Skip under e-stop — set_target would re-torque limp antennas.
                    if (_guard_ants is not None
                            and not self._motor_estop.is_set()
                            and not self._guard_stop.is_set()):
                        try:
                            if _guard_ants.tick_mic(time.monotonic()):
                                _guard_ants.apply(reachy)
                        except Exception:
                            log.debug("guard antenna mic tick failed (non-fatal)",
                                      exc_info=True)
                if stop_now:
                    break
        except Exception:
            # M24/bug8 — the patrol thread MUST NEVER crash the guardian. The
            # per-call try/excepts above already swallow robot errors; this outer
            # net catches a SETUP raise (e.g. a malformed REACHY_GUARD_* value in
            # _guard_cadence()) so the thread exits cleanly via the finally (which
            # restores auto body yaw) instead of dying through the thread
            # excepthook with the SDK left in manual-yaw mode.
            log.exception("guard patrol loop raised during setup/run; aborting "
                          "(auto body yaw restored in finally)")
        finally:
            # Stow antennas on clean exit only. Under e-stop, apply() would
            # re-command limp/disabled servos and look like "vibrating antennas".
            if (_guard_ants is not None and reachy is not None
                    and not self._motor_estop.is_set()):
                try:
                    _guard_ants.reset(stow=True)
                    _guard_ants.apply(reachy)
                except Exception:
                    log.debug("guard antennas reset on exit failed", exc_info=True)
            # Hand the base back to the daemon's automatic body-yaw derivation so
            # normal conversation/expression behaviour resumes after guard exits.
            if self._guard_yaw_restore_pending:
                self._set_automatic_body_yaw(reachy, True)
                self._guard_yaw_restore_pending = False
            log.info("guard patrol loop exiting")

    def _guard_idle_vision_pass(self, gallery) -> None:
        """M101 — one IDLE vision pass: deep-pass backfill + burst summaries.

        Called from the patrol loop ONLY when guard is engaged and CAUGHT UP
        (the controller is not tracking a live detection) and only every Nth
        idle cycle (``_GUARD_IDLE_VISION_EVERY``). It hands the session gallery
        and the shared M99 client to ``guard.vision_backfill.run_idle_pass``,
        which:
          * re-runs the deep-pass endpoint over preliminary/negative frames,
            prioritising those nearest existing detections, so the archive
            converges on LLM verdicts (budget REACHY_VISION_BACKFILL_PER_IDLE);
          * summarises M103 burst sequences that contain a detection.

        ENDPOINT-GATED + best-effort: the whole pass is a no-op unless the M99
        endpoint is configured (master enable + URL + model), and EVERY failure
        is swallowed here so an idle pass can NEVER disturb the patrol cadence,
        the alarm, or the deep pass that runs on the hot path. Surgical hook:
        ONE method + one call site (a sibling worker also edits this file)."""
        if gallery is None:
            return
        try:
            client = _get_guard_vision_llm()
            if client is None:
                return
            from ..guard import vision_backfill as _vbf
            _vbf.run_idle_pass(gallery, client)
        except Exception:
            log.debug("guard idle vision pass failed (non-fatal)", exc_info=True)

    # ---- internals -------------------------------------------------------

    def _spawn_subconscious(self) -> None:
        # M73: re-entrant lock — safe whether called bare (boot path in run())
        # or from wake() which already holds it. The is_alive() guard now runs
        # inside the lock so it can't race a concurrent _stop_subconscious()
        # nulling the thread between the check and the spawn.
        with self._lifecycle_lock:
            if self._subconscious_thread is not None and self._subconscious_thread.is_alive():
                log.warning("_spawn_subconscious: already running")
                return
            self._subconscious = SubconsciousService(
                queue=self.queue, state_machine=self.state, reachy=self._reachy,
                # M86.1 — let the subconscious stand its ambient motion (the M69
                # antenna-idle) down while guard mode owns the motors, so the
                # patrol thread is the sole driver. Read live each tick.
                suppress_ambient_fn=lambda: self._guard_suppress_ambient,
                # M86.2 — the STRONGER gate: pause ALL subconscious motor WRITES
                # (queued desires run TTS-only; no wake-up/energize on respawn)
                # so the patrol thread is the genuine sole motor driver. Read
                # LIVE (closes over self) so a subconscious (re)spawned by the
                # M77 supervisor WHILE guard is engaged comes up motor-paused —
                # exactly the live-observed respawn-mid-patrol case.
                motor_paused_fn=lambda: (
                    self._guard_motor_paused or self._look_at_busy
                    or self._antenna_indicator_busy or self._chat_track_busy
                ),
                # M24/bug1 — the ENTER-race handshake Event. The subconscious
                # SETs it around an in-flight non-tts_only motor write and CLEARs
                # it in a finally, so the patrol can bound-wait for an in-flight
                # play_move to finish before issuing its first motor command. The
                # SAME long-lived Event is shared across respawns (owned on
                # self), so the patrol always waits on the live writer.
                motor_busy_event=self._subconscious_motor_busy,
                # Issue #54 — Statue hold timeout + sticky e-stop.
                statue_idle_fn=self._statue_rest_eligible,
                estop_latched=self._motor_estop.is_set(),
                start_resting=self._take_boot_rest(),
                statue_torque_changed=self._record_statue_torque,
            )
            self._subconscious_thread = threading.Thread(
                target=self._subconscious.run, name="subconscious", daemon=True,
            )
            self._subconscious_thread.start()
            log.info("subconscious thread spawned")

    def _subconscious_supervisor_loop(self) -> None:
        """Respawn the subconscious thread if it dies while we're awake (M77).

        The subconscious owns the motors + drains the desire queue; if its
        run() raises (a daemon connection drop, an unexpected error) the daemon
        thread silently exits and the robot is left armed-but-inert — wakes are
        heard but nothing moves or speaks (observed 2026-05-30). There is no
        systemd Restart= for an in-process thread, so the guardian watches it.

        Only respawns while NOT SLEEPING: in SLEEPING the thread is
        *intentionally* absent (we tore it down), so a dead thread there is
        correct, not a fault. The SLEEPING re-check + the spawn both happen
        under ``_lifecycle_lock`` so we can't race a concurrent sleep() into
        spawning a subconscious that immediately gets torn down (or worse,
        double-owns the motors).
        """
        log.info("subconscious-supervisor started (interval=%.0fs)",
                 SUBCONSCIOUS_SUPERVISE_INTERVAL_S)
        while not self._stop.is_set():
            self._stop.wait(SUBCONSCIOUS_SUPERVISE_INTERVAL_S)
            if self._stop.is_set():
                return
            # M24/bug4 — the supervisor IS the M77 self-heal net; if its OWN loop
            # body raises (e.g. threading.Thread.start() -> RuntimeError("can't
            # start new thread") under resource exhaustion — exactly when respawn
            # matters most) this daemon thread would die with nothing supervising
            # it, permanently disabling respawn and leaving the robot armed-but-
            # inert after the next subconscious crash. Guard the body so a
            # transient failure is logged and retried next interval, like every
            # other periodic loop (power/watchdog/auto_quiet).
            try:
                # M24/bug3 — finish any deferred guard EXIT first. This must run
                # BEFORE the SLEEPING early-return: a sleep()-driven guard exit
                # whose patrol wedged leaves _guard_motor_paused True, and a later
                # wake would otherwise spawn a wrongly-paused subconscious. The
                # reconcile clears it the instant the wedged thread dies,
                # regardless of lifecycle state. No-op on every normal tick.
                self._reconcile_guard_patrol_exit()
                # Master wake-word mic switch — applied in EVERY state (before
                # the SLEEPING early-return) so turning listening off also stops
                # a voice-wake from SLEEPING. No-op when listening is on and the
                # state-driven arm logic already matches.
                self._reconcile_listening_gate()
                # ``scheduled`` scope: release the lock the moment the quiet
                # window ends, so a night sleep can never stay deaf into the
                # morning. Runs in EVERY state (the lock only matters while
                # SLEEPING, but it is cheap and stat-based).
                try:
                    self._reconcile_timed_sleep()
                    self._reconcile_scheduled_sleep_lock()
                except Exception:
                    log.debug("scheduled sleep-lock reconcile failed",
                              exc_info=True)
                if self.state.current == State.SLEEPING:
                    continue
                # M62 — keep the wake-word locked out while a conversation is live
                # (folded app only; no-op otherwise). Done outside the lifecycle
                # lock: arm/disarm touch only the listener, which is independently
                # thread-safe, and we don't want to hold the lock across it.
                self._reconcile_wake_arm_for_conversation()
                try:
                    self._reconcile_wake_word_sleep_only()
                except Exception:
                    log.debug("wake-word sleep-only reconcile failed",
                              exc_info=True)
                with self._lifecycle_lock:
                    # Re-check under the lock: a sleep() may have landed between the
                    # wait and here.
                    if self._stop.is_set() or self.state.current == State.SLEEPING:
                        continue
                    t = self._subconscious_thread
                    if t is not None and not t.is_alive():
                        log.warning(
                            "subconscious thread is dead while awake (state=%s) — "
                            "respawning", self.state.current.value)
                        # _spawn_subconscious() is re-entrant and its is_alive()
                        # guard passes for a dead thread, so this replaces it.
                        self._spawn_subconscious()
            except Exception:
                log.exception(
                    "subconscious-supervisor tick raised; continuing (the "
                    "supervisor must outlive any single failure)")

    def _stop_subconscious(self) -> None:
        # M73: hold the lock across the ENTIRE stop, including the join. The old
        # subconscious holds the file-based motor_lock until its thread exits, so
        # we must not let a concurrent _spawn start a new one until the join
        # completes (else the new thread crash-loops on MotorLockHeld). Blocking
        # a racing wake for up to DEFAULT_T_SHUTDOWN_S is the correct, intended
        # serialisation — you cannot wake mid-teardown.
        with self._lifecycle_lock:
            if self._subconscious is None:
                return
            log.info("stopping subconscious...")
            self._subconscious.stop()
            if self._subconscious_thread:
                self._subconscious_thread.join(timeout=DEFAULT_T_SHUTDOWN_S)
                if self._subconscious_thread.is_alive():
                    log.warning("subconscious thread did not exit within %ds", DEFAULT_T_SHUTDOWN_S)
            self._subconscious = None
            self._subconscious_thread = None
            log.info("subconscious stopped")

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

    def _cancel_look_at(self, reason: str, timeout_s: float = 3.0) -> None:
        """Cancel + join the look-at one-shot (issue #54)."""
        t = self._look_at_thread
        if t is None or not t.is_alive():
            return
        log.info("look_at: cancelling in-flight one-shot (%s)", reason)
        self._look_at_cancel.set()
        t.join(timeout=timeout_s)
        if t.is_alive():
            log.warning("look_at: one-shot did not exit within %.1fs — its "
                        "motor writes are gated off by the cancel flag", timeout_s)
        else:
            self._look_at_cancel.clear()
            self._look_at_busy = False
        # An SDK write already in progress can survive cancellation. The
        # writer releases its own pause in its finally block, after it returns.

    def _take_boot_rest(self) -> bool:
        """Issue #59 — one-shot: True for the first subconscious spawn of a
        rested (daemon-disabled, unlocked Statue/Sleep) boot only."""
        v = bool(self._boot_rest_pending)
        self._boot_rest_pending = False
        return v

    def _estop_latched(self) -> bool:
        """Issue #54: the sticky operator e-stop (``kill_motors``) is set."""
        return self._motor_estop.is_set()

    def _drop_reenable_after_kill(self, verbs, *, killed_in_batch: bool):
        """Issue #54: the request loop runs ``kill_motors`` ahead of the rest of
        a drained batch; an ``enable_motors`` in that same batch must not then
        lift the fresh e-stop (it may have been queued before the kill).

        Issue #60: ONLY a kill drained in this same batch drops the re-enable.
        A standalone ``enable_motors`` against an older (or boot-restored)
        latch is the operator's deliberate clear and must run — previously
        any latched e-stop swallowed it, so the latch could never be lifted
        from the WebUI or the verb."""
        if killed_in_batch and any(
                v[0] == live_contracts.VERB_ENABLE_MOTORS for v in verbs):
            log.warning("enable_motors dropped: kill_motors in the same "
                        "request batch")
            return [v for v in verbs
                    if v[0] != live_contracts.VERB_ENABLE_MOTORS]
        return verbs

    def enable_motors(self, reason: str = "manual") -> bool:
        """Issue #54 — the explicit operator re-enable after ``kill_motors``.

        Clears the sticky e-stop latch (guardian + live subconscious + the
        persisted file) and re-applies the wake-word policy (disarmed while
        e-stopped).

        Issue #60: re-enabling never stands Reachy up by itself. Motors stay
        at rest in the current mode (asleep, or a rested Statue when awake)
        until a real trigger — wake word, wave or desire — energises them.
        """
        was = self._motor_estop.is_set()
        log.warning("enable_motors verb (reason=%s, was_estopped=%s)", reason, was)
        self._motor_estop.clear()
        estop_latch.clear(reason=f"enable_motors:{reason}")
        if self._look_at_thread is None or not self._look_at_thread.is_alive():
            self._look_at_cancel.clear()
        svc = self._subconscious
        if svc is not None:
            try:
                svc.clear_estop()
            except Exception:
                log.debug("clear_estop failed", exc_info=True)
            # Issue #60: no energise here. The e-stop left the motors
            # torque-off in place, so treat that as a Statue rest: the next
            # wake / wave energises without yanking the torso to centre.
            if getattr(svc, "motors_resting", None) is not False:
                try:
                    svc.statue_rested = True
                except Exception:
                    log.debug("enable_motors: statue_rested flag failed",
                              exc_info=True)
        try:
            self._arm_wake_word()
        except Exception:
            log.debug("enable_motors: wake-word re-arm failed", exc_info=True)
        if (self.state.current != State.SLEEPING and self._wait_in_statue
                and self._statue_wait_allowed()):
            try:
                self._enter_statue("enable_motors")
            except Exception:
                log.debug("enable_motors: statue re-enter failed", exc_info=True)
        self._publish_state()
        self._record_mode("motor_wake")
        return True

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

    def _inactivity_loop(self) -> None:
        """**Inactivity timer**, not a liveness watchdog. Sleeps the system
        when no user activity has been seen for ``t_idle_sleep_s``.

        Naming note: the prior name `_watchdog_loop` (and the
        `guardian-watchdog` thread name) misled readers into thinking this
        method also watched the subconscious THREAD for liveness — it does
        not. The subconscious thread's liveness is delegated to systemd's
        `Restart=on-failure`; there is no in-process poll of
        `_subconscious_thread.is_alive()` today. Renamed in M51-era cleanup
        to honor the M8 sweep finding (org-audit weak-point #5).
        """
        log.info("inactivity-timer started (T_idle_sleep=%.0fs)", self._idle_sleep_s())
        while not self._stop.is_set():
            threshold = self._return_to_sleep_s()
            self._stop.wait(min(max(threshold / 5.0, 1.0), 15.0))
            if self._stop.is_set():
                return
            # M24/bug5 — guard the loop body. touch_activity()/last_user_event_age()
            # do filesystem ops on the tmpfs activity file (mkdir/touch/stat) that
            # can raise OSError (tmpfs full on the disk-tight Pi) or FileNotFoundError
            # (a stat() TOCTOU). An unguarded raise would kill this daemon thread
            # and the robot would never auto-sleep again — motors energised forever,
            # the sleep-time volume fade never runs. Log + retry next interval.
            try:
                if self.state.current == State.SLEEPING:
                    continue
                # M24/bug13 — never auto-sleep WHILE GUARD MODE IS ENGAGED. Guard
                # mode is deliberate active watching (a sentry that must keep
                # watching); it ends ONLY on an explicit guard toggle-off or an
                # explicit sleep request, NOT the routine idle timer. Live repro
                # (2026-06-05): guard engaged at 03:06, the 300s idle timer fired
                # sleep() at 03:11 — exiting guard, stopping the patrol, and arming
                # the M89 wake-dampening that then blocked the user. Keep the
                # activity clock fresh (same grace pattern as a live chat below) so
                # a FULL fresh idle window must elapse AFTER guard exits before we
                # consider sleeping.
                if self._guard_mode_active:
                    self.touch_activity()
                    continue
                # A live reply / in-flight turn keeps us awake. An idle open
                # chat does not: the clock resets only on a real chat turn
                # (note_engagement), not on every tick and not on raw mic.
                if self._turn_blocks_sleep():
                    continue
                reason = self._timeout_sleep_reason()
                if reason is None:
                    # Active again within the window — leave idle mode if we were
                    # in it so a fresh idle window must elapse before it animates
                    # or sleeps again.
                    self._idle.reset()
                    continue
                # Statue used to wait indefinitely (issue #48). After a noise
                # wake that left the robot stuck awake; it now uses the same
                # origin-based return-to-sleep timer, silently, no idle dance.
                # no_person is always silent (Statue, idle, or abandoned chat).
                if self._statue or reason == "no_person":
                    self._commit_timeout_sleep(reason)
                    continue
                # Idle past the threshold. Hand off to the idle-mode step:
                # default ON, it animates a while then escalates to sleep; with
                # idle mode OFF it preserves the historical autosleep behaviour.
                # Extracted to _idle_step so the decision is unit-testable
                # without spinning the timer thread.
                self._idle_step(time.monotonic())
            except Exception:
                log.exception("inactivity-timer tick raised; continuing")

    # ``_idle_since`` / ``_idle_last_anim`` now live on the IdleController; these
    # properties keep the historical attribute names working for existing call
    # sites + tests during the incremental decomposition.
    @property
    def _idle_since(self) -> float | None:
        return self._idle.since

    @_idle_since.setter
    def _idle_since(self, value: float | None) -> None:
        self._idle.since = value

    @property
    def _idle_last_anim(self) -> float:
        return self._idle.last_anim

    @_idle_last_anim.setter
    def _idle_last_anim(self, value: float) -> None:
        self._idle.last_anim = value

    def _idle_step(self, now: float) -> str:
        """One idle-mode decision + action for the inactivity timer.

        The caller has already established the robot is idle past
        ``t_idle_sleep_s`` and is not SLEEPING / guarding / mid-chat. Delegates
        the sequencing to the IdleController, injecting the four guardian side
        effects it drives. Returns the controller's action string (an
        ``idle_mode.ACTION_*`` value, or ``"autosleep"`` / ``"stay"`` on the
        idle-mode-off fallback path)."""
        return self._idle.step(now, IdleActions(
            sleep=self._commit_timeout_sleep,
            touch=self.touch_activity,
            arm_wake_word=self._arm_wake_word,
            animate=self._play_idle_animation,
        ))

    def _play_idle_animation(self) -> None:
        """Enqueue one calm idle animation for the subconscious (motor owner).

        Picks a "still alive" primitive present in the live registry; a missing
        pool / enqueue hiccup is best-effort and must never wedge the timer."""
        try:
            from ..expression.primitives import default_registry
            available = set(default_registry().all().keys())
        except Exception:
            log.debug("idle-mode registry read failed (non-fatal)", exc_info=True)
            return
        name = idle_mode.pick_idle_animation(available)
        if name is None:
            return
        try:
            self.queue.enqueue(MotionDesire(
                source="reaction", intent="calm", prosody="calm",
                intensity=0.3, duration_hint_s=1.0, interruptible=True,
                primitives=[name],
            ))
            log.info("idle-mode: enqueued idle animation %s", name)
        except Exception:
            log.debug("idle-mode enqueue failed (non-fatal)", exc_info=True)

    # ---- active mode (behaviours/active_mode) -----------------------------

    def _active_mode_loop(self) -> None:
        """Self-initiate a conversation on an ambient-noise breach, then exit if
        no person is seen. Inert while the (default-OFF) toggle is off — it just
        reads the noise band and ticks the ActiveModeController, which decides.

        Two cadences in one ~2.5 s loop: a noise sample every tick (to catch the
        upward edge of a spoken word), and — while self-engaged — a person-
        detection every ~10 s (expensive, so paced). Best-effort: a tick that
        raises is logged and the loop continues."""
        from ..behaviours import active_mode
        log.info("active-mode loop started")
        while not self._stop.is_set():
            # Faster ticks when self-engaged for near-constant webcam person detection + torso tracking
            wait_s = 0.7 if (getattr(self, "_active", None) and self._active.active) else 2.0
            self._stop.wait(wait_s)
            if self._stop.is_set():
                return
            try:
                if not active_mode.enabled():
                    if self._active.active:
                        self._active.reset()  # toggle flipped off mid-engage
                        self._active_had_prelim = False
                        self._active_target_yaw = 0.0
                        self._active_target_pitch = 0.0
                    continue
                actions = self._active_actions()
                if self._active.active:
                    # Self-engaged. If the conversation has since ended (robot is
                    # idle again), leave active mode and resume watching noise;
                    # otherwise run the paced presence check.
                    engaged_for = time.monotonic() - (self._active.engaged_since or 0.0)
                    if self._active_idle() and engaged_for > 5.0:
                        self._active.reset()
                        self._active_had_prelim = False
                        self._active_target_yaw = 0.0
                        self._active_target_pitch = 0.0
                    elif (time.monotonic() - self._active_last_presence) >= 1.0:
                        self._active_last_presence = time.monotonic()
                        res = self._active_grab_and_detect_person()
                        seen = bool(res and res.get("present"))
                        jpeg = res.get("jpeg") if isinstance(res, dict) else None
                        horiz_offset = res.get("center_offset") if isinstance(res, dict) else None
                        vert_offset = res.get("vertical_offset") if isinstance(res, dict) else None
                        self._active.on_presence_tick(seen, time.monotonic(),
                                                      actions=actions)
                        if seen:
                            # persist for UI component using helper (exercises grab -> seen -> persist)
                            try:
                                self._persist_from_res(res, jpeg)
                            except Exception:
                                log.debug("active persist failed (non-fatal)", exc_info=True)
                            self._handle_active_person_prelim_and_deep(jpeg)
                            self._active_track_to_center(horiz_offset, vert_offset)
                    continue
                cur = self._read_noise_class()
                if cur is not None:
                    action = self._active.on_noise_sample(
                        cur, time.monotonic(), idle=self._active_idle(),
                        actions=actions)
                    if action == "engage":
                        self._active_had_prelim = False
                        self._active_target_yaw = 0.0
                        self._active_target_pitch = 0.0
            except Exception:
                log.exception("active-mode loop tick raised; continuing")

    # ---- wave-to-chat (issue #48) -----------------------------------------

    # Pacing: one pose pass every WAVE_IDLE_INTERVAL_S while nobody is seen,
    # every WAVE_PERSON_INTERVAL_S while a person is in view, and back-to-back
    # (inference-bound: ~0.6 s at imgsz 320 on the loaded CM4, i.e. ~1.6 Hz)
    # while a hand is raised AND for WAVE_BURST_HOLD_S after the last raised
    # sample, so one blurred / mislocated wrist mid-wave doesn't drop the loop
    # back to slow sampling and lose the swings.
    WAVE_IDLE_INTERVAL_S = 0.8
    # Issue #82 — Statue idle default (~1.5 s); chat/active pacing unchanged.
    WAVE_STATUE_IDLE_INTERVAL_S = 1.5
    WAVE_PERSON_INTERVAL_S = 0.3
    WAVE_HEARTBEAT_S = 30.0
    WAVE_BURST_INTERVAL_S = 0.0
    WAVE_BURST_HOLD_S = 3.0
    # Skip pose when the tiny greyscale diff is still and nobody was seen
    # in this window (issue #82).
    WAVE_STILL_HOLD_S = 3.0
    # Issue #84 — changed-pixel fraction on the <=64 px grey+blur frame
    # after area-downsample. 0.02 skips typical webcam noise (>=80%) and
    # still fires on a hand-sized moving block. Overridable at runtime via
    # user_settings ``wave_diff_thresh``.
    # Issue #93 — after peek/torque-off or a mode change, wait
    # ``wave_settle_s`` then hard re-seed; if stage 1 stays hot with no
    # person for ``wave_reseed_s``, re-seed again.
    WAVE_DIFF_THRESH = 0.02
    WAVE_FORCE_POSE_S = 10.0
    STATUE_CAMERA_MAX_FPS = 3.0

    def _wave_interval(self, now: float | None = None) -> float:
        """Sleep before the next wave-loop pose pass (see pacing above)."""
        now = time.monotonic() if now is None else now
        if (self._wave.detector.hand_raised
                or now < getattr(self, "_wave_burst_until", 0.0)):
            return self.WAVE_BURST_INTERVAL_S
        if getattr(self, "_wave_person_seen", False):
            return self.WAVE_PERSON_INTERVAL_S
        if getattr(self, "_statue", False):
            try:
                from ..core import user_settings
                v = user_settings.get("wave_idle_interval_s")
                if v is not None:
                    return float(v)
            except Exception:
                pass
            return self.WAVE_STATUE_IDLE_INTERVAL_S
        return self.WAVE_IDLE_INTERVAL_S

    def _wave_loop(self) -> None:
        """Feed camera pose samples to the WaveToChatController. Best-effort:
        a tick that raises is logged and the loop continues."""
        log.info("wave-to-chat loop started")
        self._wave_stats_reset()
        while not self._stop.is_set():
            try:
                self._wave_heartbeat()
            except Exception:
                log.debug("wave heartbeat failed", exc_info=True)
            # Issue #84 — Sleep is audio-only. Park on the mode-change event
            # so we do not grab/decode frames, run frame-diff, or pose.
            if self._wave_sleeping():
                self._wave_wait_until_awake()
                continue
            tracking = self._chat_track_eligible()
            if tracking:
                interval = self._chat_track_interval()
            else:
                interval = self._wave_interval()
            self._wave_pace(interval)
            if self._stop.is_set():
                return
            if self._wave_sleeping():
                continue
            try:
                if tracking:
                    self._chat_track_tick()
                else:
                    self._chat_track_release()
                    self._wave_tick()
            except Exception:
                log.exception("wave-to-chat tick raised; continuing")

    # ---- chat tracking (issue #50) ----------------------------------------

    CHAT_TRACK_INTERVAL_S = 0.1   # pose inference (~0.5 s) paces the loop
    # Issue #56 (C8): while STT / the LLM's first tokens are in flight, the
    # tracker yields the CPU (one pose pass at most every this many seconds).
    CHAT_TRACK_BUSY_INTERVAL_S = 1.5

    def _chat_track_interval(self) -> float:
        try:
            from ..core import cpu_budget
            if cpu_budget.busy():
                return self.CHAT_TRACK_BUSY_INTERVAL_S
        except Exception:
            pass
        return self.CHAT_TRACK_INTERVAL_S

    def _anim_handoff_clear(self) -> None:
        try:
            self._anim_handoff.clear()
        except Exception:
            log.debug("anim-handoff clear failed", exc_info=True)

    def anim_gate(self):
        """Engaged + lock-on snapshot for subconscious animations."""
        from ..expression.anim_handoff import evaluate_gate, user_turn_age_s
        now = time.monotonic()
        chat = bool(self._chat_active())
        speaking = self.state.current == State.SPEAKING
        return evaluate_gate(
            chat_active=chat,
            user_turn_age_s=user_turn_age_s(),
            speaking=speaking,
            statue=bool(self._statue),
            sleeping=self.state.current == State.SLEEPING,
            idle=(self.state.current == State.IDLE and not chat
                  and not self._statue),
            wave_sampling=bool(self._statue) or (
                not chat and self._wave_eligible()),
            lock_held_s=self._tracker.lock_held_s(now),
            lock_error_deg=self._tracker.lock_error_deg,
        )

    def _chat_track_eligible(self) -> bool:
        from ..behaviours import chat_tracking
        return (self._reachy is not None
                and chat_tracking.enabled()
                and self._chat_active()
                and self.state.current not in (State.SLEEPING,)
                and not self._sleep_locked()
                and not self._guard_mode_active
                and not self._statue
                and not self._motor_estop.is_set()
                and not self._look_at_busy)

    def _chat_track_grab(self):
        """One frame -> (keypoints|None, width, height)."""
        media = getattr(self._reachy, "media", None)
        if media is None:
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        try:
            frame = media.get_frame()
        except Exception:
            log.debug("chat-track: get_frame failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        if frame is None or not hasattr(frame, "shape"):
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        h, w = frame.shape[:2]
        try:
            kps = self._wave_estimator().primary_keypoints(frame)
        except Exception:
            log.debug("chat-track: pose failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        self.note_person(kps is not None, vision_ok=True)
        return kps, w, h

    def _chat_track_actual_pose(self):
        """Live (body_yaw_deg, None, None) after a gesture, or None if unknown.

        Head euler is not in ``get_current_joint_positions``; unknown axes are
        left None so the tracker only resyncs when a comparable axis drifted.
        """
        r = self._reachy
        if r is None:
            return None
        getter = getattr(r, "get_current_joint_positions", None)
        if not callable(getter):
            return None
        try:
            got = getter()
            head = got[0] if isinstance(got, (tuple, list)) and got else None
            if head is None:
                return None
            body = math.degrees(float(head[0]))
            return (body, None, None)
        except Exception:
            return None

    def _camera_paused_for_chat(self) -> bool:
        """#208: REACHY_CHAT_CAMERA_PAUSE=1 and a chat is active."""
        from ..behaviours import chat_camera_pause
        return chat_camera_pause.enabled() and self._chat_active()

    @contextmanager
    def _chat_track_writer(self, timeout_s=0.0):
        # Lifecycle transitions and other Guardian claimants use this same lock.
        # Announce the pause before checking for an in-flight subconscious write.
        if not self._lifecycle_lock.acquire(blocking=False):
            yield False
            return
        try:
            if (self._look_at_busy or self._guard_motor_paused or self._guard_mode_active
                    or self._antenna_indicator_busy or self._motor_estop.is_set()
                    or self._stop.is_set() or self._statue or self._sleep_locked()
                    or self.state.current == State.SLEEPING):
                yield False
                return
            self._chat_track_busy = True
            try:
                yield self._wait_subconscious_motor_idle(timeout_s)
            finally:
                self._chat_track_busy = False
        finally:
            self._lifecycle_lock.release()

    def _chat_track_tick(self, now: float | None = None) -> str:
        from ..behaviours.chat_tracking import target_from_keypoints
        now = time.monotonic() if now is None else now
        if self._camera_paused_for_chat():
            self._tracker.pause(now)   # hold pose; no frame, no pose model
            return "camera-paused"
        if self._anim_handoff.motors_paused(now):
            kps, w, h = self._chat_track_grab()
            self._tracker.observe(target_from_keypoints(kps, w, h), now)
            return "paused"
        if self._subconscious_motor_busy.is_set():
            self._tracker.pause(now, actual=self._chat_track_actual_pose())
            return "busy"
        kps, w, h = self._chat_track_grab()
        with self._chat_track_writer() as acquired:
            if not acquired:
                self._tracker.pause(now, actual=self._chat_track_actual_pose())
                return "busy"
            cmd = self._tracker.step(target_from_keypoints(kps, w, h), now)
            if cmd is None:
                return "hold"
            self._chat_track_command(cmd)
            return cmd.reason

    TRACK_ORIENT_HOLD_S = 20.0

    def _chat_track_orient(self) -> None:
        """Wave: FIRST turn the torso to the waver (blocking, ~0.9 s), before
        the greeting gesture; head tracking keeps them in view in the chat."""
        from ..behaviours import chat_tracking
        if (not chat_tracking.enabled() or self._reachy is None
                or self._motor_estop.is_set()
                or self._sleep_locked()
                or self._statue
                or self._guard_mode_active or self._look_at_busy):
            return
        # Issue #54 — single writer: let an in-flight subconscious gesture
        # finish before the guardian's own torso move.
        with self._chat_track_writer(2.0) as acquired:
            if not acquired:
                return
            kps, w, h = self._wave_last_sample
            now = time.monotonic()
            cmd = self._tracker.orient(chat_tracking.target_from_keypoints(kps, w, h), now)
            if cmd is None:
                return
            # The chat may not report active for a moment: don't let the loop's
            # out-of-chat release swing the body straight back.
            self._track_hold_until = now + self.TRACK_ORIENT_HOLD_S
            self._chat_track_command(cmd)
            rest = cmd.duration - (time.monotonic() - now)
            if rest > 0:
                self._stop.wait(rest)

    def _chat_track_release(self) -> None:
        """Out of chat: if tracking left the robot turned, ease back."""
        if not self._tracker.engaged:
            return
        if time.monotonic() < self._track_hold_until:
            return
        # Issue #54 — another owner has the motors now (guard patrol,
        # look-at, sleep teardown, e-stop): forget the tracked pose instead of
        # issuing a second concurrent head/body goto. A gesture in flight
        # just defers the release to a later tick.
        if (self._guard_mode_active or self._look_at_busy
                or self._motor_estop.is_set()
                or self.state.current == State.SLEEPING
                or self._statue
                or self._sleep_locked()):
            self._tracker.reset()
            return
        with self._chat_track_writer() as acquired:
            if not acquired:
                return
            cmd = self._tracker.release()
            if cmd is not None:
                self._chat_track_command(cmd)

    def _chat_track_command(self, cmd) -> None:
        if (self._reachy is None or self._motor_estop.is_set()
                or self._statue or self._sleep_locked()
                or self.state.current == State.SLEEPING):
            return
        try:
            from reachy_mini.utils import create_head_pose  # type: ignore
            yaw = float(cmd.head_yaw)
            pitch = float(cmd.head_pitch)
            roll = 0.0
            try:
                from ..expression import think_cue
                off = think_cue.current_head_offset()
                if off is not None:
                    yaw += float(off.yaw_deg)
                    pitch += float(off.pitch_deg)
                    roll = float(off.roll_deg)
            except Exception:
                pass
            try:
                head = create_head_pose(yaw=yaw, pitch=pitch, roll=roll,
                                        degrees=True)
            except TypeError:
                head = create_head_pose(yaw=yaw, pitch=pitch, degrees=True)
            # Head-only correction: SDK body_yaw=None keeps the current yaw, so
            # the base servo is not re-targeted (motor-whine fix).
            body = (math.radians(cmd.body_yaw)
                    if getattr(cmd, "body_changed", True) else None)
            log.info("chat-track: %s -> body=%.1f%s head_yaw=%.1f pitch=%.1f",
                     cmd.reason, cmd.body_yaw, "" if body is not None else "(hold)",
                     cmd.head_yaw, cmd.head_pitch)
            # Head + optional body_yaw only. Never antennas — chat hold
            # is a once-off pose write; tracking must not poke XL330s.
            self._reachy.goto_target(head=head, body_yaw=body,
                                     duration=cmd.duration)
        except Exception:
            log.debug("chat-track: goto failed (non-fatal)", exc_info=True)

    def _wave_eligible(self) -> bool:
        """Awake-but-idle in Active mode with a camera, not self-engaged by
        active mode and not e-stopped."""
        return (self._reachy is not None
                and self._active_idle()
                and not self._active.active
                and not self._motor_estop.is_set()
                and not self._sleep_locked())

    def _wave_estimator(self):
        if self._wave_pose is None:
            from ..guard.pose import shared_estimator
            self._wave_pose = shared_estimator()
        return self._wave_pose

    @staticmethod
    def _tiny_grey(frame):
        """Cheap downsampled greyscale for the idle frame-diff (issue #84).

        Returns None when ``frame`` is not an array (existing tests feed
        ``object()``); the caller then runs pose instead of skipping.
        """
        from ..behaviours.wave_motion import preprocess
        return preprocess(frame)

    def _wave_motion_gate(self):
        gate = getattr(self, "_wave_motion", None)
        if gate is None:
            from ..behaviours.wave_motion import WaveMotionGate
            gate = WaveMotionGate()
            self._wave_motion = gate
        return gate

    def _wave_diff_thresh(self) -> float:
        try:
            from ..core import user_settings
            v = user_settings.get("wave_diff_thresh")
            if v is not None:
                return float(v)
        except Exception:
            pass
        return float(self.WAVE_DIFF_THRESH)

    def _wave_settle_s(self) -> float:
        from ..behaviours.wave_motion import settle_s
        return settle_s()

    def _wave_reseed_s(self) -> float:
        from ..behaviours.wave_motion import reseed_s
        return reseed_s()

    def _wave_on_view_change(self, now: float | None = None,
                             *, settle: bool = True) -> None:
        """Mode change or peek/torque-off: settle, then hard re-seed."""
        gate = self._wave_motion_gate()
        now = time.monotonic() if now is None else float(now)
        if settle:
            gate.begin_settle(now, self._wave_settle_s())
        else:
            gate.reset()
            gate.pending_reseed = True

    def _wave_note_stage1_diff(self, gate) -> None:
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return
        frac = float(getattr(gate, "last_frac", 0.0) or 0.0)
        thresh = float(getattr(gate, "last_effective_thresh", 0.0)
                       or self._wave_diff_thresh())
        st["stage1_diff_sum"] = float(st.get("stage1_diff_sum", 0.0)) + frac
        st["stage1_diff_n"] = int(st.get("stage1_diff_n", 0)) + 1
        st["stage1_diff_max"] = max(float(st.get("stage1_diff_max", 0.0)), frac)
        st["stage1_thresh"] = thresh

    def _wave_has_motion(self, frame) -> bool:
        """True if stage-1 sees motion, or we cannot tell (opaque frame)."""
        return self._wave_motion_gate().has_motion(
            frame, thresh=self._wave_diff_thresh())

    def _bump_wave_stat(self, key: str, n: int = 1) -> None:
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return
        st[key] = st.get(key, 0) + n

    def _wave_sleeping(self) -> bool:
        return _guardian_asleep(self)

    def _notify_wave_loop(self) -> None:
        ev = getattr(self, "_wave_mode_event", None)
        if ev is not None:
            ev.set()

    def _wave_wait_until_awake(self) -> None:
        """Park the wave loop in Sleep: no frames, no diff, no pose."""
        ev = getattr(self, "_wave_mode_event", None)
        while not self._stop.is_set() and self._wave_sleeping():
            if ev is None:
                self._stop.wait(30.0)
                continue
            ev.wait(timeout=30.0)
            ev.clear()

    def _wave_pace(self, interval: float) -> None:
        """Wait for the next tick, or until stop / a mode change."""
        if self._stop.is_set():
            return
        ev = getattr(self, "_wave_mode_event", None)
        if ev is None:
            self._stop.wait(interval)
            return
        ev.wait(timeout=interval)
        ev.clear()

    def _wave_grab_keypoints(self, now: float | None = None):
        """One camera frame -> primary person's COCO-17 keypoints (or None).

        Issue #84 Statue two-stage: stage 1 is a cheap motion pass (tiny
        grey + blur vs a slow background). Stage 2 (pose) runs only when
        stage 1 sees motion, or when the forced periodic check fires, so
        a slowly entering person is never missed forever. Sleep never
        grabs.

        Issue #93: after peek/torque-off or a mode change, stage 1 waits
        a short settle then hard re-seeds from the current frame. If it
        flags motion for ``wave_reseed_s`` and pose sees nobody, re-seed.
        """
        if self._wave_sleeping():
            return None
        reachy = self._reachy
        media = getattr(reachy, "media", None) if reachy is not None else None
        if media is None:
            self.note_person(False, vision_ok=False)
            return None
        try:
            frame = media.get_frame()
        except Exception:
            log.debug("wave-to-chat: get_frame failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None
        if frame is None:
            self.note_person(False, vision_ok=False)
            return None
        now = time.monotonic() if now is None else now
        tiny = self._tiny_grey(frame)
        motion = True
        gate = None
        if tiny is not None:
            self._bump_wave_stat("stage1_ticks")
            gate = self._wave_motion_gate()
            motion = gate.has_motion_tiny(
                tiny, thresh=self._wave_diff_thresh(), now=now)
            self._wave_note_stage1_diff(gate)
            if motion:
                self._bump_wave_stat("stage1_motion")
        last_pose = getattr(self, "_wave_last_pose_ts", 0.0)
        if last_pose <= 0:
            self._wave_last_pose_ts = now
            last_pose = now
        forced = (now - last_pose) >= self.WAVE_FORCE_POSE_S
        if tiny is not None and not motion and not forced:
            self._bump_wave_stat("diff_skips")
            if gate is not None:
                gate.note_still()
            shape = getattr(frame, "shape", None)
            if shape is not None and len(shape) >= 2:
                self._wave_last_sample = (None, shape[1], shape[0])
            return None
        try:
            kps = self._wave_estimator().primary_keypoints(frame)
        except Exception:
            log.debug("wave-to-chat: pose failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None
        self.note_person(kps is not None, vision_ok=True, now=now)
        self._wave_last_pose_ts = now
        self._bump_wave_stat("pose_runs")
        if gate is not None and motion:
            if kps is None:
                gate.reseed_if_stuck(
                    now, person=False, duration_s=self._wave_reseed_s())
            else:
                gate.reseed_if_stuck(now, person=True)
        shape = getattr(frame, "shape", None)
        if shape is not None and len(shape) >= 2:
            self._wave_last_sample = (kps, shape[1], shape[0])
        return kps

    def _wave_tick(self, now: float | None = None) -> str:
        """One wave-to-chat step; returns the controller outcome."""
        from ..behaviours import wave_to_chat
        now = time.monotonic() if now is None else now
        if self._wave_sleeping():
            # Sleep: audio-only wake. No grab, no frame-diff, no pose.
            return INELIGIBLE
        cfg = wave_to_chat.config()
        self._wave.set_min_waves(cfg.min_waves)
        if not cfg.enabled:
            return self._wave.on_pose(None, now, enabled=False, eligible=False,
                                      cooldown_s=cfg.cooldown_s, actions=None)
        if not self._wave_eligible():
            return self._wave.on_pose(None, now, enabled=True, eligible=False,
                                      cooldown_s=cfg.cooldown_s, actions=None)
        kps = self._wave_grab_keypoints(now=now)
        try:
            self.publish_wave_stats()
        except Exception:
            log.debug("wave stats publish failed", exc_info=True)
        was_raised = self._wave.detector.hand_raised
        out = self._wave.on_pose(
            kps, now, enabled=True, eligible=True, cooldown_s=cfg.cooldown_s,
            actions=WaveActions(greet=self._enqueue_wave_back_desire,
                                start_chat=self._wave_start_chat))
        self._wave_note_sample(kps, was_raised, now)
        return out

    # ---- wave-loop heartbeat (observability) ------------------------------

    def _wave_stats_reset(self) -> None:
        self._wave_stats = {"ticks": 0, "eligible": 0, "person": 0,
                            "shoulders": 0, "raised": 0,
                            "pose_runs": 0, "diff_skips": 0,
                            "stage1_ticks": 0, "stage1_motion": 0,
                            "stage1_diff_sum": 0.0, "stage1_diff_n": 0,
                            "stage1_diff_max": 0.0, "stage1_thresh": 0.0}
        self._wave_stats_ts = time.monotonic()

    @classmethod
    def live_guardian(cls):
        return live_guardian()

    @classmethod
    def _register_live(cls, g) -> None:
        _register_live(g)

    @classmethod
    def _unregister_live(cls, g) -> None:
        _unregister_live(g)

    def wave_dash_snapshot(self) -> dict[str, Any]:
        """Numbers-only stage-1 snapshot for /debug/camera_dash (#103)."""
        st = getattr(self, "_wave_stats", None) or {}
        ticks = int(st.get("stage1_ticks", 0) or 0)
        motion = int(st.get("stage1_motion", 0) or 0)
        pose_runs = int(st.get("pose_runs", 0) or 0)
        skips = int(st.get("diff_skips", 0) or 0)
        total = pose_runs + skips
        n = int(st.get("stage1_diff_n", 0) or 0)
        diff_mean = (float(st.get("stage1_diff_sum", 0.0)) / n) if n else 0.0
        gate = getattr(self, "_wave_motion", None)
        settle = None
        reseed = None
        if gate is not None:
            try:
                settle = bool(gate.settling())
            except Exception:
                settle = bool(getattr(gate, "last_settling", False))
            reseed = bool(getattr(gate, "pending_reseed", False))
        return {
            "stage1_ticks": ticks,
            "stage1_motion": motion,
            "pose_runs": pose_runs,
            "diff_skips": skips,
            "skip_pct": round(100.0 * skips / total, 1) if total else 0.0,
            "stage1_diff_mean": round(diff_mean, 3),
            "stage1_diff_max": round(float(st.get("stage1_diff_max", 0.0) or 0.0), 3),
            "stage1_thresh": round(float(st.get("stage1_thresh", 0.0) or 0.0), 3),
            "settle": settle,
            "reseed": reseed,
        }

    def publish_wave_stats(self) -> None:
        """Write the in-process snapshot to the wave-stats file (no secrets)."""
        from ..core.state_paths import persistent_path
        path = persistent_path("REACHY_WAVE_STATS_FILE", "wave-stats.json")
        payload = self.wave_dash_snapshot()
        tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            log.debug("publish wave stats failed (non-fatal)", exc_info=True)

    def _wave_note_sample(self, kps, was_raised: bool,
                          now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._wave_person_seen = kps is not None
        if kps is not None:
            self._wave_person_seen_ts = now
        if self._wave.detector.hand_raised:
            self._wave_burst_until = now + self.WAVE_BURST_HOLD_S
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return
        st["eligible"] += 1
        if kps is not None:
            st["person"] += 1
            try:
                ok = [len(kps[i]) >= 3 and float(kps[i][2]) >= 0.4 for i in (5, 6)]
                if any(ok):
                    st["shoulders"] += 1
            except Exception:
                pass
        raised = self._wave.detector.hand_raised
        if raised:
            st["raised"] += 1
            if not was_raised:
                log.info("wave-to-chat: hand raised — sampling fast for a wave")

    def _wave_heartbeat(self, now: float | None = None) -> bool:
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return False
        now = time.monotonic() if now is None else now
        st["ticks"] += 1
        if now - self._wave_stats_ts < self.WAVE_HEARTBEAT_S:
            return False
        armed = None
        try:
            armed = self._listener.is_armed() if self._listener is not None else None
        except Exception:
            pass
        n = int(st.get("stage1_diff_n", 0) or 0)
        diff_mean = (float(st.get("stage1_diff_sum", 0.0)) / n) if n else 0.0
        diff_max = float(st.get("stage1_diff_max", 0.0) or 0.0)
        thresh = float(st.get("stage1_thresh", 0.0) or self._wave_diff_thresh())
        log.info("wave-to-chat heartbeat: %ds ticks=%d eligible=%d person=%d "
                 "shoulders=%d hand-raised=%d pose_runs=%d diff_skips=%d "
                 "stage1_ticks=%d stage1_motion=%d "
                 "stage1_diff_mean=%.4f stage1_diff_max=%.4f "
                 "stage1_thresh=%.4f | statue=%s chat=%s wake_armed=%s",
                 int(now - self._wave_stats_ts), st["ticks"], st["eligible"],
                 st["person"], st["shoulders"], st["raised"],
                 st.get("pose_runs", 0), st.get("diff_skips", 0),
                 st.get("stage1_ticks", 0), st.get("stage1_motion", 0),
                 diff_mean, diff_max, thresh,
                 self._statue, self._chat_active(), armed)
        try:
            self.publish_wave_stats()
        except Exception:
            log.debug("wave stats publish failed", exc_info=True)
        self._wave_stats_reset()
        return True

    # Wave-back body sequence: two big, clearly visible greeting emotions
    # back to back, starting immediately (live feedback: one welcoming1
    # at 0.7 was too subtle to read as "it saw me").
    WAVE_BACK_PRIMITIVES = ["enthusiastic1", "welcoming1"]

    # Spoken hello: subconscious announce TTS is master-gated OFF by default
    # (WIP voice mismatch), so the hello comes from the chat agent itself — a
    # user-role conv-inject line once the new session is live.
    WAVE_HELLO_TIMEOUT_S = 30.0
    WAVE_HELLO_PROMPT = (
        "(Someone just waved at you to start a conversation. Greet them warmly "
        "in one short sentence, then ask what they would like to talk about.)"
    )

    def _enqueue_wave_back_desire(self) -> None:
        """Wave back: an energetic greet sequence plus the persona's greeting line in its own voice (same
        text/voice source as the wake greet; spoken only when the announce TTS
        gate is on — the chat agent's hello covers the default-off case)."""
        try:
            p = current_persona()
        except Exception:
            log.debug("current_persona() failed; generic wave greeting", exc_info=True)
            p = None
        text = (p.greeting if p and getattr(p, "greeting", None)
                else _next_wake_greeting())
        voice = p.voice if p else None
        # Issue #54 — out of a Statue rest the motors are torque-off: bring
        # them up (bounded) BEFORE the torso-orient write, which would
        # otherwise land on limp motors.
        try:
            self._ensure_motors_energized("wave", timeout_s=6.0)
        except Exception:
            log.debug("wave: energise failed (non-fatal)", exc_info=True)
        try:
            self._chat_track_orient()
        except Exception:
            log.debug("chat-track: orient failed (non-fatal)", exc_info=True)
        log.info("wave-to-chat: enqueue wave-back greeting (%s)",
                 "+".join(self.WAVE_BACK_PRIMITIVES))
        self.queue.enqueue(MotionDesire(
            source="reaction", intent="greet", prosody="energetic",
            intensity=1.0, duration_hint_s=4.0,
            primitives=list(self.WAVE_BACK_PRIMITIVES),
            announce_text=text, announce_voice=voice,
        ))

    def _wave_start_chat(self) -> None:
        """Enter chat from IDLE — the wake-word IDLE re-summon path, minus the
        persona switch (no wake-word was said) and minus the spoken greet
        (the wave-back desire already carries it)."""
        if self._sleep_locked():
            self._note_sleep_lock_block("wave")
            return
        # Issue #54 — serialise with sleep()/wake(): a wave landing while a
        # sleep() tears down must not start a chat on a sleeping robot.
        with self._lifecycle_lock:
            if (not self._conversation_allowed()
                    or self.state.current != State.IDLE
                    or self._motor_estop.is_set()
                    or self._sleep_locked()
                    or self._chat_active()):
                log.info("wave-to-chat: chat not allowed now — skipped")
                return
            self._wave_start_chat_locked()

    def _wave_start_chat_locked(self) -> None:
        self._idle.reset()
        # Like a wake-word chat summon: force the speaker back up even when
        # the SFX mute-all latch holds it at 0% (otherwise the chat is mute).
        try:
            self._restore_volume_on_wake(force=True)
        except Exception:
            log.debug("wave-to-chat volume restore failed (non-fatal)", exc_info=True)
        started_at = time.time()
        self._start_conversation(reason="wave")
        # A wave after a noise wake keeps origin noise and does not reset
        # the short return-to-sleep clock. A later real chat turn does.
        if not self._chat_active():
            return
        mode_history.wake("wave")
        if self.WAVE_HELLO_TIMEOUT_S <= 0:
            self._wave_spoken_hello(started_at, timeout_s=0.0)
        else:
            threading.Thread(target=self._wave_spoken_hello, args=(started_at,),
                             name="guardian-wave-hello", daemon=True).start()

    def _wave_spoken_hello(self, started_at: float,
                           timeout_s: float | None = None) -> bool:
        """Have the chat agent say hello: wait (up to ``timeout_s``) for the
        new session's conv-alive heartbeat, then inject a user-role prompt so
        the agent greets in its own voice. Returns True iff injected."""
        from ..agents import completion_handler as ch
        timeout_s = self.WAVE_HELLO_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            if self._stop.is_set() or not self._chat_active():
                log.info("wave-to-chat: chat ended before the hello — skipped")
                return False
            try:
                alive = ch.CONV_ALIVE_FILE.stat().st_mtime >= started_at - 1.0
            except OSError:
                alive = False
            if alive:
                try:
                    ch._inject_into_live_conv(self.WAVE_HELLO_PROMPT, role="user")
                    log.info("wave-to-chat: asked the chat agent to say hello")
                    return True
                except Exception:
                    log.warning("wave-to-chat: hello inject failed", exc_info=True)
                    return False
            if time.monotonic() >= deadline:
                log.warning("wave-to-chat: chat session not live after %.0fs — "
                            "no spoken hello", timeout_s)
                return False
            self._stop.wait(0.25)

    # ---- Statue: wait for a wave or a wake-word (issue #48 amendment) -----

    # After leaving Statue for a chat, don't re-enter for this long even if
    # the chat probe still reads inactive (covers a slow conv start).
    STATUE_RETURN_GRACE_S = 5.0

    @staticmethod
    def _restore_stale_listening_hold() -> bool:
        try:
            from ..behaviours import listening
            if listening.held_by_conversation():
                log.info("listening: stale chat hold from a previous run — restoring")
                return bool(listening.restore_after_conversation())
        except Exception:
            log.debug("stale listening hold restore failed", exc_info=True)
        return False

    @staticmethod
    def _reset_stale_listening_off() -> bool:
        try:
            from ..behaviours import listening
            return bool(listening.reset_on_boot())
        except Exception:
            log.debug("listening boot reset failed (non-fatal)", exc_info=True)
            return False

    def _apply_boot_sleep_lock(self) -> bool:
        """Boot-time sleep-lock decision (docs/SLEEP_LOCK.md). Returns True iff a
        persisted lock is in force, after moving the state machine to
        SLEEPING (no subconscious, no motor energise, no boot chat) and
        torquing off whatever the daemon energised on its own start."""
        try:
            had_timer = sleep_lock.enabled() and timed_sleep.is_armed()
            # Expiry during downtime still boots asleep for this restart.
            locked = had_timer or sleep_lock.is_locked()
            if not locked:
                from ..audio import night_volume
                if night_volume.should_sleep_locked_now():
                    locked = sleep_lock.lock(reason="boot:sleep-quiet")
            if not locked:
                return False
        except Exception:
            log.debug("boot sleep-lock read failed (non-fatal)", exc_info=True)
            return False
        if self.state.current != State.SLEEPING:
            if not self.state.transition(State.SLEEPING,
                                         reason="boot:sleep_locked"):
                log.warning("boot: sleep lock set but could not enter "
                            "SLEEPING (state=%s)", self.state.current.value)
                return False
        # The daemon energises the motors on its own start (wake_up_on_start)
        # — after a reboot a locked robot used to sit in SLEEPING holding
        # torque (motor whine). Torque off now (never energise).
        self._boot_torque_off("boot:sleep_locked")
        if had_timer:
            timed_sleep.reconcile(self._preserve_quiet_sleep_lock)
        log.info("boot: sleep lock set — staying asleep with torque off "
                 "until a deliberate wake")
        return True

    @staticmethod
    def _boot_animate_enabled() -> bool:
        """``REACHY_SLEEP_LOCK_BOOT_ANIMATE`` (default 1): lower the head with
        ``goto_sleep`` before disabling torque on a locked boot. 0 → just
        disable (the head drops under gravity)."""
        raw = (os.environ.get("REACHY_SLEEP_LOCK_BOOT_ANIMATE") or "1")
        return raw.strip().lower() not in ("0", "off", "false", "no")

    def _daemon_motor_mode(self) -> str | None:
        """Daemon motor mode (``enabled``/``disabled``/…) or None if unknown."""
        return daemon_motors.motor_mode()

    def _boot_torque_off(self, reason: str) -> bool:
        """Boot-time torque-off for a sleep-locked / e-stopped start.

        * Daemon already ``disabled`` (e.g. launched with
          ``--no-wake-up-on-start``): no ``goto_sleep`` (it must never
          re-energise a resting robot) — just publish rest.
        * ``enabled``: ``goto_sleep`` first (unless the animate knob is off or
          the e-stop is latched) so the head lowers gently, then disable.
        * Unknown / gravity-compensation: disable without animating.

        Then verify the daemon reports ``disabled`` (one retry, falling back
        to the daemon's own ``set_mode/disabled``). Returns True iff torque is
        confirmed off. Never raises.
        """
        try:
            mode = self._daemon_motor_mode()
            if mode == daemon_motors.MODE_DISABLED:
                log.info("%s: daemon motors already disabled — skipping "
                         "goto_sleep (no re-energise)", reason)
                self._publish_motors_resting(reason)
                return True
            animate = (mode == daemon_motors.MODE_ENABLED
                       and self._boot_animate_enabled())
            log.warning("%s: daemon motor mode=%s — torque off (animate=%s)",
                        reason, mode, animate)
            self._ensure_torque_off(reason, animate=animate)
            mode = self._daemon_motor_mode()
            if mode is None or mode == daemon_motors.MODE_DISABLED:
                if mode is None:
                    log.warning("%s: could not read daemon motor mode to "
                                "verify torque-off", reason)
                    return False
                log.info("%s: daemon confirms motors disabled", reason)
                return True
            log.warning("%s: daemon still reports mode=%s after disable — "
                        "retrying", reason, mode)
            self._ensure_torque_off(f"{reason}:retry", animate=False)
            mode = self._daemon_motor_mode()
            if mode != daemon_motors.MODE_DISABLED:
                daemon_motors.set_mode_disabled()
                mode = self._daemon_motor_mode()
            if mode == daemon_motors.MODE_DISABLED:
                log.info("%s: daemon confirms motors disabled (retry)", reason)
                self._publish_motors_resting(reason)
                return True
            log.error("%s: motors may still be energised (daemon mode=%s)",
                      reason, mode)
            return False
        except Exception:
            log.exception("%s: boot torque-off failed (non-fatal)", reason)
            return False

    @staticmethod
    def _publish_motors_resting(reason: str) -> None:
        try:
            from ..subconscious import motor_state
            motor_state.write_motors_resting()
        except Exception:
            log.debug("%s: write_motors_resting failed", reason, exc_info=True)

    def _restore_persisted_estop(self) -> bool:
        """Restore a persisted ``kill_motors`` latch into ``_motor_estop``.
        Returns True iff the latch was set on disk (and is now set in memory).
        Only the ``enable_motors`` verb clears it."""
        try:
            if not estop_latch.is_latched():
                return False
        except Exception:
            log.debug("boot estop-latch read failed (non-fatal)", exc_info=True)
            return False
        self._motor_estop.set()
        rec = estop_latch.read() or {}
        log.warning("boot: persisted motor e-stop restored (reason=%s) — "
                    "motors stay off until enable_motors",
                    rec.get("reason"))
        return True

    def _apply_boot_statue(self, boot_mode: str) -> bool:
        """Boot-time Statue decision (called from run() before the listener
        budget is chosen). Returns True iff the guardian boots into Statue —
        i.e. boot mode 'statue' and not already SLEEPING — in which case no
        boot conversation is started."""
        if boot_mode != "statue" or self.state.current == State.SLEEPING:
            return False
        self._wait_in_statue = True
        self._statue = True
        self._set_pose_coexist(True)
        self._wake_origin = WAKE_ORIGIN_BOOT
        self._wake_return_upgraded = False
        log.info("statue: boot — waiting for a wave or wake word")
        return True

    @staticmethod
    def _set_pose_coexist(allowed: bool) -> None:
        try:
            from ..guard.pose import set_wakeword_coexist
            set_wakeword_coexist(allowed)
        except Exception:
            log.debug("pose coexist toggle failed (non-fatal)", exc_info=True)

    def _statue_wait_allowed(self) -> bool:
        """Statue may be (re-)entered: awake, not guarding, no chat, not
        e-stopped, no look-at running. Sleep / Guard / e-stop keep their
        exclusions."""
        return (self.state.current not in (State.SLEEPING,)
                and not self._guard_mode_active
                and not self._chat_active()
                and not self._motor_estop.is_set()
                and not self._look_at_busy)

    def _prepare_statue_budget(self) -> None:
        """Statue holds BOTH the wake-word detectors and the small pose model:
        drop the heavy vision (look-at YOLO-World, guard detector) but keep
        the pose model, then claim wake-word RAM and load the detectors."""
        self._set_pose_coexist(True)
        self._unload_vision(keep_pose=True)
        try:
            from ..core.feature_budget import WAKEWORD, acquire
            acquire(WAKEWORD)
        except Exception:
            log.debug("acquire wakeword budget (statue) failed (non-fatal)",
                      exc_info=True)
        self._load_wake_models()

    def _enter_statue(self, reason: str, *, resting: bool | None = None) -> None:
        """Enter (or re-enter) Statue: stand still, run the wave detector and
        arm the wake-word. Caller checks :meth:`_statue_wait_allowed`."""
        if self.state.current != State.IDLE:
            try:
                self.state.transition(State.IDLE, reason=f"statue:{reason}")
            except Exception:
                log.debug("statue: IDLE normalise failed", exc_info=True)
        self._statue = True
        try:
            self._anim_handoff.abort("statue")
        except Exception:
            log.debug("anim-handoff abort on statue failed", exc_info=True)
        self._prepare_statue_budget()
        self._idle.reset()
        self._arm_wake_word()
        self._wave_on_view_change(settle=True)
        self._publish_state()
        self._notify_wave_loop()
        self._record_mode(mode_history.trigger(reason), resting=resting)
        log.info("statue: waiting for a wave or wake word (reason=%s)", reason)

    def _leave_statue(self, reason: str) -> None:
        """Leave Statue for a chat (or an explicit body-only wake): drop the
        wake-word detectors back to the awake vision budget. No-op when not in
        Statue. ``_wait_in_statue`` is kept, so the chat ending returns here."""
        if not self._statue:
            return
        self._statue = False
        self._statue_left_ts = time.monotonic()
        self._statue_camera_ts = 0.0
        self._set_pose_coexist(False)
        self._anim_handoff_clear()
        self._wave_on_view_change(settle=True)
        self._prepare_vision_budget()
        log.info("statue: leaving (reason=%s)", reason)

    def _drop_statue(self, reason: str) -> None:
        """Sleep / Guard / e-stop: clear the Statue flag without touching the
        RAM budget (those paths manage it themselves). ``_wait_in_statue`` is
        kept so returning to awake-idle resumes Statue."""
        if not self._statue:
            return
        self._statue = False
        self._statue_left_ts = time.monotonic()
        self._statue_camera_ts = 0.0
        self._set_pose_coexist(False)
        self._anim_handoff_clear()
        self._wave_on_view_change(settle=True)
        log.info("statue: suspended (%s)", reason)

    def _reconcile_statue(self, now: float | None = None) -> bool:
        """Poll-loop tick: return to Statue once a chat (or Guard) is over.
        Returns True iff it (re-)entered Statue on this tick."""
        if not self._wait_in_statue or self._statue:
            return False
        now = time.monotonic() if now is None else now
        if now - self._statue_left_ts < self.STATUE_RETURN_GRACE_S:
            return False
        if not self._statue_wait_allowed():
            return False
        self._enter_statue("idle-again")
        return True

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

    def _active_track_to_center(self, horiz_offset: float | None, vert_offset: float | None = None) -> None:
        """When a person/face is seen off-center (from active-mode webcam detection),
        issue small proportional body/torso yaw (to center horizontally) + head pitch
        (forward/backward tilt/nod to match face vertically in frame) using the pure helpers.

        horiz_offset: -1 left ... +1 right  → body_yaw (torso pan)
        vert_offset:  -1 top  ... +1 bottom → head pitch (prefers 'face' label for vertical face centering)

        This is forward/back pitch (nod to look up/down at face height), **not** side-to-side roll or head yaw.

        Writes activity marker (announce_marker module) on meaningful correction
        so realtime WS + webui topbar/audit can show it.
        """
        if self._reachy is None:
            return
        if horiz_offset is None and vert_offset is None:
            return

        dur = 0.35
        target_yaw = _yaw_delta(horiz_offset)
        target_pitch = _pitch_delta(vert_offset)

        # Motor-whine fix: the helpers' 0.02 offset deadband still let through
        # ~0.25 deg yaw / ~0.14 deg pitch corrections every tick (detection
        # jitter). Only act on a step >= REACHY_MOTOR_DEADBAND_DEG (0.5 deg).
        from ..core import setpoint_filter as _spf
        _db = _spf.deadband_deg()
        did_yaw = abs(math.degrees(target_yaw)) >= max(_db, 0.06)
        did_pitch = abs(target_pitch) >= max(_db, 0.1)
        if not did_yaw and not did_pitch:
            return

        # update our running targets (for incremental)
        if getattr(self, "_active_target_yaw", None) is None:
            self._active_target_yaw = 0.0
        if getattr(self, "_active_target_pitch", None) is None:
            self._active_target_pitch = 0.0
        if did_yaw:
            self._active_target_yaw = max(-0.85, min(0.85, self._active_target_yaw + target_yaw))
        if did_pitch:
            self._active_target_pitch = max(-12.0, min(12.0, self._active_target_pitch + target_pitch))
        # Keep both a margin inside the SDK limits (no-op at today's ranges).
        _safe = _spf.clamp_away_from_limits(math.degrees(self._active_target_yaw),
                                            math.degrees(self._active_target_yaw),
                                            self._active_target_pitch)
        if _safe.clamped:
            self._active_target_yaw = math.radians(_safe.body_yaw)
            self._active_target_pitch = _safe.head_pitch

        # Build head pose *first* (with correct pitch) so we only claim+command what we can perform
        head_pose = None
        if did_pitch:
            try:
                from reachy_mini.utils import create_head_pose  # type: ignore
                head_pose = create_head_pose(pitch=float(self._active_target_pitch), yaw=0.0, degrees=True)
            except Exception:
                log.debug("create_head_pose unavailable for active face tilt (non-fatal)")
                head_pose = None   # NO wrong 0-pitch fallback; only correct pitch or None

        log_parts = []
        if did_yaw:
            log_parts.append(f"yaw={self._active_target_yaw:.2f}")
        if did_pitch and head_pose is not None:
            log_parts.append(f"pitch={self._active_target_pitch:.1f}°")
        log.info("active-mode: centering on person/face (horiz=%.2f vert=%.2f) -> %s  # head_pitch = forward/back tilt",
                 horiz_offset or 0.0, vert_offset or 0.0, ", ".join(log_parts))

        # write audit marker ONLY for commands we will actually issue (so pure-pitch + no module does not claim pitch)
        try:
            from ..core.announce_marker import write_announce_marker
            msg = f"active-mode: centering person (horiz={horiz_offset or 0:.2f} vert={vert_offset or 0:.2f})"
            if did_yaw:
                msg += f" yaw={self._active_target_yaw:.2f}"
            if did_pitch and head_pose is not None:
                msg += f" head_pitch(forward/back)={self._active_target_pitch:.1f}°"
            write_announce_marker(msg)
        except Exception:
            pass  # best effort, never break tracking

        # issue commands (best effort)
        # Pure pitch case will issue head=pose if we built it; no silent drop
        try:
            if did_yaw:
                sety = getattr(self._reachy, "set_target_body_yaw", None)
                if callable(sety):
                    sety(self._active_target_yaw)

            kw = {}
            if head_pose is not None:
                kw["head"] = head_pose
            if did_yaw:
                kw["body_yaw"] = self._active_target_yaw

            if kw:
                # Pitch-only: body_yaw=None keeps the torso (SDK default 0.0
                # re-centred it — issue #54).
                kw.setdefault("body_yaw", None)
                self._reachy.goto_target(**kw, duration=dur)
            elif did_pitch and head_pose is not None:
                self._reachy.goto_target(head=head_pose, duration=dur,
                                         body_yaw=None)
        except Exception:
            log.debug("active-mode face/torso goto failed (non-fatal)", exc_info=True)

    def _persist_active_detection(self, jpeg: bytes | None, yaw_delta: float, pitch_delta: float, has_person: bool, has_face: bool) -> None:
        """Persist last relevant active detection image + deltas for webui vector component.
        Best-effort; never affect tracking.
        """
        try:
            from ..core.ephemeral_paths import path_for
            img_p = path_for("active_last_detection_jpg")
            meta_p = path_for("active_last_detection_json")
            if jpeg:
                img_p.write_bytes(jpeg)
            d = {
                "ts": time.time(),
                "yaw_delta": float(yaw_delta or 0.0),
                "pitch_delta": float(pitch_delta or 0.0),
                "has_person": bool(has_person),
                "has_face": bool(has_face),
            }
            meta_p.write_text(json.dumps(d))
        except Exception:
            log.debug("persist active detection failed (non-fatal)", exc_info=True)

    def _persist_from_res(self, res: dict, jpeg: bytes | None) -> None:
        """Extract offsets/has/deltas from grab res and persist. Called from active loop on seen."""
        if not res or not res.get("present"):
            return
        horiz = res.get("center_offset")
        vert = res.get("vertical_offset")
        yaw_d = _yaw_delta(horiz) if horiz is not None else 0.0
        pitch_d = _pitch_delta(vert) if vert is not None else 0.0
        has_p = bool(res.get("has_person")) if isinstance(res, dict) else (horiz is not None)
        has_f = bool(res.get("has_face")) if isinstance(res, dict) else (vert is not None)
        self._persist_active_detection(jpeg, yaw_d, pitch_d, has_p, has_f)

    def _active_grab_and_detect_person(self) -> dict:
        """Grab one camera frame off the shared connection.
        Returns dict with present, jpeg, center_offset (horiz for torso yaw), vertical_offset (face y for head pitch),
        bbox, face_bbox etc.
        Uses fast prelim (Haar) pass. Time-bounded worker.
        center_offset: normalized (-1 left ... +1 right) for base/torso pan
        vertical_offset: normalized (-1 top ... +1 bottom); prefers explicit "face" label for head pitch (forward/back tilt)
        """
        reachy = self._reachy
        if reachy is None:
            return {"present": False, "center_offset": None, "vertical_offset": None, "has_person": False, "has_face": False}
        result = {"present": False, "center_offset": None, "bbox": None, "vertical_offset": None, "has_person": False, "has_face": False}

        def _work() -> None:
            try:
                frame = reachy.media.get_frame()
                if frame is None:
                    return
                detector = self._wake_person_detector or _get_guard_detector()
                # Prelim detection: use fast Haar pass (deep_scan=False) to
                # quickly determine presence without paying full YOLO cost every tick.
                # This speeds up preliminary reaction in active mode.
                dets = detector.detect(frame, deep_scan=False)
                result["present"] = _detections_have_person(dets)
                # Use pure helper (TDD-shipped) for horiz + face-preferring vert offsets.
                try:
                    fw = frame.shape[1] if hasattr(frame, "shape") and len(getattr(frame, "shape", [])) > 1 else 640
                    fh = frame.shape[0] if hasattr(frame, "shape") and len(getattr(frame, "shape", [])) > 0 else 480
                    h, v = _compute_person_offsets(dets, fw, fh)
                    if h is not None:
                        result["center_offset"] = h
                        result["has_person"] = True
                    if v is not None:
                        result["vertical_offset"] = v
                    # keep bbox for jpeg/deep pass consumers (best effort)
                    if result["present"] and dets:
                        person_like = [d for d in dets if getattr(d, "label", "").lower() in ("person", "face", "body")] or list(dets)
                        if person_like:
                            best = max(person_like, key=lambda d: (getattr(d, "bbox", (0,0,0,0))[2] or 0) * (getattr(d, "bbox", (0,0,0,0))[3] or 0))
                            x, y, bw, bh = getattr(best, "bbox", (0, 0, 1, 1))
                            result["bbox"] = (int(x), int(y), int(bw), int(bh))
                        faces = [d for d in dets if getattr(d, "label", "").lower() == "face"]
                        if faces:
                            bestf = max(faces, key=lambda d: (getattr(d, "bbox", (0,0,0,0))[2] or 0) * (getattr(d, "bbox", (0,0,0,0))[3] or 0))
                            fx, fy, fbw, fbh = getattr(bestf, "bbox", (0, 0, 1, 1))
                            result["face_bbox"] = (int(fx), int(fy), int(fbw), int(fbh))
                            result["has_face"] = True
                except Exception:
                    pass
                # Stash a jpeg for potential second-stage LLM + slack if person seen.
                if result.get("present"):
                    try:
                        import cv2
                        ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
                        if ok:
                            result["jpeg"] = buf.tobytes()
                    except Exception:
                        pass
            except Exception:
                log.debug("active-mode person-detect raised (non-fatal)",
                          exc_info=True)

        w = threading.Thread(target=_work, name="active-mode-person-detect",
                             daemon=True)
        w.start()
        w.join(timeout=_wake_person_budget_s())
        return result  # dict with present + optional jpeg for stage 2

    def _handle_active_person_prelim_and_deep(self, jpeg: bytes | None) -> None:
        """Two-stage for active mode person detection (user request):
        1. Prelim: on first person after noise breach, play shock/surprised animation immediately (fast path).
        2. Deep: use Vision LLM (if configured) to analyze unique features of person(s), then TTS announce + Slack post with image.

        Prelim is cheap Haar-based. LLM is best-effort and off the presence hot path.
        """
        if not getattr(self, '_active_had_prelim', False):
            self._active_had_prelim = True
            # Stage 1: preliminary reaction (shock)
            try:
                self.queue.enqueue(MotionDesire(
                    source="reaction",
                    intent="alert",
                    prosody="energetic",
                    intensity=0.8,
                    duration_hint_s=1.5,
                    interruptible=True,
                    primitives=["surprised1"],  # shock / surprised for prelim detection
                ))
                log.info("active-mode: prelim shock animation on person detection")
            except Exception:
                log.debug("active-mode prelim anim failed (non-fatal)", exc_info=True)

            # Also keep the dance if configured (can be second expressive stage)
            try:
                actions = self._active_actions()
                from ..behaviours import active_mode as am
                if am.dance_on_person_detection():
                    actions.play_dance()
            except Exception:
                pass

            # Stage 2: LLM analysis (once per engage) for unique features desc
            # then TTS + Slack with image.
            if jpeg:
                try:
                    client = _get_guard_vision_llm()
                    if client is None or not client.is_configured():
                        self._enqueue_announce_desire("I see someone here.", reason="active")
                        self._try_post_active_slack(jpeg, labels=["person"], desc="someone detected in active mode")
                    else:
                        verdict = client.verify(jpeg)
                        if verdict:
                            desc = (verdict.description or "a person").strip()
                            labels = verdict.labels or ["person"]
                            text = f"I see {desc}."
                            self._enqueue_announce_desire(text, reason="active-llm")
                            self._try_post_active_slack(jpeg, labels=labels, desc=desc)
                        else:
                            self._enqueue_announce_desire("I see someone here.", reason="active")
                            self._try_post_active_slack(jpeg, labels=["person"], desc="person detected")
                except Exception:
                    log.debug("active-mode deep LLM stage failed (non-fatal)", exc_info=True)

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

    def _stop_conversation(self, *, reason: str = "") -> None:
        """Stop the conv loop and clear the activity heartbeat. Never raises."""
        try:
            from ..conversation import wake_preroll
            wake_preroll.cancel(reason or "conversation stopped")
        except Exception:
            log.warning("wake pre-roll cancel failed (reason=%s)", reason,
                        exc_info=True)
        try:
            from ..conversation import live_diarize
            live_diarize.close_from_guardian()
        except Exception:
            log.debug("live diarize close on stop failed (reason=%s)",
                      reason, exc_info=True)
        try:
            from ..conversation import pipecat_client
            pipecat_client.close_from_guardian()
        except Exception:
            log.debug("pipecat close on stop failed (reason=%s)",
                      reason, exc_info=True)
        try:
            self.conscious.stop()
        except Exception:
            log.exception("conscious.stop failed (reason=%s)", reason)
        # Drop any TTS still buffered in the media player (Refs #53).
        try:
            from ..tts.audio_sink import _flush_media_player
            if getattr(self, "_reachy", None) is not None and not getattr(self.conscious, "owns_audio", False):
                _flush_media_player(self._reachy)
        except Exception:
            log.debug("media flush on hang-up failed (reason=%s)", reason,
                      exc_info=True)
        self._chat_volume_restore(reason)
        try:
            from ..conscious.conv_activity import clear_conversation_activity
            clear_conversation_activity()
        except Exception:
            log.debug("clear_conversation_activity failed (reason=%s)",
                      reason, exc_info=True)
        # Drop stale alive marker so UI doesn't show chat while stopped.
        try:
            from ..core.ephemeral_paths import path_for
            p = path_for("conv_alive")
            if p.exists():
                p.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            from ..behaviours import listening
            listening.restore_after_conversation()
        except Exception:
            log.debug("listening restore after conversation failed (reason=%s)",
                      reason, exc_info=True)

    # Hold the speaker at the preferred (night-capped) level for the whole
    # chat: re-assert every CHAT_VOLUME_REASSERT_S. Inside quiet hours this
    # is the night volume_pct, not 100%. First wait up to
    # CHAT_LIVE_TIMEOUT_S for the session audio to come up.
    CHAT_LIVE_TIMEOUT_S = 30.0
    CHAT_VOLUME_REASSERT_S = 5.0

    def _chat_volume_up(self, reason: str = "") -> None:
        """Chat entry: remember the current level (once per chat) and raise
        the speaker to the preferred (night-capped) level. Never raises."""
        if _guardian_asleep(self):
            # No chat while asleep; never raise the speaker/amp in Sleep.
            log.info("volume: chat entry ignored while SLEEPING (reason=%s)",
                     reason)
            return
        amp_restore = getattr(self, "_amp_restore", None)
        if amp_restore is not None:
            amp_restore(f"chat:{reason}")
        try:
            self._volume_fade_cancel.set()
            if self._pre_chat_volume is None:
                cur = self._volume.current_percent()
                self._pre_chat_volume = int(cur) if cur is not None else -1
            # Bump generation so any prior re-assert thread exits (Refs #53).
            self._chat_volume_gen += 1
            gen = self._chat_volume_gen
            from ..audio.volume import set_chat_user_muted
            set_chat_user_muted(False)
            self._volume.restore_full()
            log.info("volume: chat entry -> preferred/night-capped (reason=%s, was %s)",
                     reason, self._pre_chat_volume)
        except Exception:
            log.debug("chat volume up failed (non-fatal)", exc_info=True)
            return
        if self.CHAT_VOLUME_REASSERT_S <= 0 and self.CHAT_LIVE_TIMEOUT_S <= 0:
            return
        started_at = time.time()
        threading.Thread(
            target=self._chat_volume_reassert, args=(started_at, gen),
            name="guardian-chat-volume", daemon=True,
        ).start()

    def _chat_volume_reassert(self, started_at: float, gen: int = 0) -> None:
        """Keep the speaker at the preferred (night-capped) level for the chat.

        Waits until the conversation heartbeat is fresh (or the live timeout
        elapses), then re-asserts raise_target_percent() every
        CHAT_VOLUME_REASSERT_S until the chat ends. Inside quiet hours that
        target is the night volume_pct, not 100%.

        ``gen`` must match ``self._chat_volume_gen``; hang-up / a newer chat
        bumps the generation so orphan threads cannot undo restore or silence.
        """
        from ..agents import completion_handler as ch
        from ..audio.volume import chat_user_muted, raise_target_percent
        live_deadline = time.monotonic() + max(0.0, self.CHAT_LIVE_TIMEOUT_S)
        saw_live = self.CHAT_LIVE_TIMEOUT_S <= 0
        while (
            not self._stop.is_set()
            and self._chat_active()
            and gen == self._chat_volume_gen
            # Sleep lock (docs/SLEEP_LOCK.md): never re-assert while asleep.
            and not _guardian_asleep(self)
        ):
            if not saw_live:
                try:
                    saw_live = ch.CONV_ALIVE_FILE.stat().st_mtime >= started_at - 1.0
                except OSError:
                    saw_live = False
                if not saw_live and time.monotonic() < live_deadline:
                    self._stop.wait(0.5)
                    continue
                saw_live = True  # timeout: assert anyway while chat is up
            try:
                # Silence tool owns the mixer until unmute / hang-up / new chat.
                if chat_user_muted():
                    pass
                elif not self._chat_active() or gen != self._chat_volume_gen:
                    return
                else:
                    cur = self._volume.current_percent()
                    target = raise_target_percent()
                    if cur is None or cur < target:
                        # Re-check after the read — hang-up may have won the race.
                        if (
                            not self._chat_active()
                            or gen != self._chat_volume_gen
                            or chat_user_muted()
                        ):
                            return
                        self._volume.set_percent(target)
                        log.info(
                            "volume: chat live -> re-asserted %d%% (was %s)",
                            target, cur,
                        )
            except Exception:
                log.debug("chat volume re-assert failed", exc_info=True)
            if self.CHAT_VOLUME_REASSERT_S <= 0:
                return
            self._stop.wait(self.CHAT_VOLUME_REASSERT_S)

    def _chat_volume_restore(self, reason: str = "") -> None:
        """Chat end: restore the pre-chat level (e.g. the night-volume dim or
        an SFX mute-all 0%). No-op if no chat raised it. Never raises."""
        # Invalidate re-assert workers before touching the mixer (Refs #53).
        self._chat_volume_gen += 1
        from ..audio.volume import set_chat_user_muted
        set_chat_user_muted(False)
        prev, self._pre_chat_volume = self._pre_chat_volume, None
        if prev is None or prev < 0 or prev >= 100:
            return
        try:
            self._volume.set_percent(prev)
            log.info("volume: chat ended -> restored pre-chat %d%% (reason=%s)",
                     prev, reason)
        except Exception:
            log.debug("chat volume restore failed (non-fatal)", exc_info=True)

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

    # Backwards-compat alias so any external caller (tests, other modules)
    # that still references _watchdog_loop keeps working. Schedule for
    # removal after one release cycle.
    _watchdog_loop = _inactivity_loop

    def _agent_run_watcher_loop(self) -> None:
        """M84 — poll pending_agent_runs.json and deliver results as notifications.

        SubmitAgentTaskTool (conv) appends a run_id here on submit and returns
        to the conversation immediately.  This loop checks the authoritative
        Hermes ``/v1/runs/{id}`` endpoint every ``POLL_S`` seconds.  On a
        terminal status it enqueues a notification (spoken via TTS + shown in
        WebUI) and removes the run from the pending list.

        Uses ``asyncio.run()`` per iteration so we can reuse the async
        HermesAgent client without needing a persistent event loop.
        """
        # TODO: if Hermes ever gains a push/webhook callback, replace the
        # poll loop with a persistent SSE subscription per run on a dedicated
        # asyncio loop (like MCPHost's daemon thread). asyncio.run() per tick
        # is fine for now but spins up a fresh event loop every 15 s.
        import asyncio

        POLL_S = 15.0

        while not self._stop.is_set():
            self._stop.wait(POLL_S)
            if self._stop.is_set():
                break
            try:
                self._agent_run_watcher_tick()
            except Exception:
                log.exception("agent-run-watcher: tick failed")

    def _agent_run_watcher_tick(self) -> None:
        """Single iteration of the run-watcher — split out for testability.

        Intentionally synchronous + urllib-only so it works safely in a
        background thread without requiring an asyncio event loop (Python 3.12+
        changed thread event-loop semantics; asyncio.run() in a guardian
        worker thread is unreliable)."""
        import json
        import urllib.error
        import urllib.request
        from ..agents import pending_runs
        from ..agents.hermes import hermes_url, hermes_key
        from ..notifications.models import NotificationRequest
        from ..notifications.nqueue import default_queue

        runs = pending_runs.read_all()
        if not runs:
            return

        url_base = hermes_url()
        if not url_base:
            return

        headers = {"Accept": "application/json"}
        key = hermes_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"

        for run in runs:
            run_id = run.get("run_id")
            if not run_id:
                continue
            try:
                req = urllib.request.Request(
                    f"{url_base}/v1/runs/{run_id}", headers=headers)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    final = json.loads(resp.read())
            except Exception:
                log.warning("agent-run-watcher: final() failed for %s",
                            run_id, exc_info=True)
                continue

            status = final.get("status") or "unknown"
            if status not in ("completed", "failed", "cancelled"):
                log.debug("agent-run-watcher: run %s still %s", run_id, status)
                continue

            task_label = run.get("task_summary", "your task")[:80]
            output = (final.get("output") or "").strip()

            if status == "completed" and output:
                message = f"Agent result for '{task_label}': {output}"
                urgency = "high"
            else:
                err = final.get("error") or "no output returned"
                message = f"Agent task '{task_label}' {status}: {err}"
                urgency = "medium"

            try:
                default_queue().enqueue(
                    NotificationRequest(
                        message=message,
                        title="Agent task complete",
                        source="hermes",
                        urgency=urgency,
                    ),
                    source="hermes",
                )
                log.info("agent-run-watcher: run %s %s → notification queued",
                         run_id, status)
            except Exception:
                log.warning("agent-run-watcher: enqueue failed for %s",
                            run_id, exc_info=True)

            pending_runs.remove(run_id)

    # Issue #56 (C2): request-file stat cadence inside the 1 s poll tick.
    REQUEST_POLL_FAST_S = 0.2
    # Startup: a request queue older than this was meant for a dead guardian.
    STALE_REQUEST_MAX_AGE_S = 10.0
    # Issue #56 (C6): republish the state file at least this often so WebUI
    # readers can tell a live guardian from a crashed one (updated_at age).
    HEARTBEAT_S = 5.0

    def _request_poll_loop(self) -> None:
        """Poll the guardian-request file for control verbs from the WebUI.

        Verbs (M8 sleep/wake + M59 e-stop pair):
          * ``sleep``         — animate to rest, then disable (existing M8).
          * ``wake``          — leave SLEEPING, re-energize (existing M8).
          * ``kill_motors``   — M59.4: disable motors NOW, no goto_sleep.
          * ``terminate_conv``— M59.5: SIGTERM the conv process, re-arm wakeword.

        Path is env-overridable (REACHY_GUARDIAN_REQUEST_FILE) via
        live_contracts. ``drain_guardian_requests`` takes the whole queue under
        the writers' flock (issue #56) and still parses a legacy multi-line
        ``action\\nreason`` payload. The WebUI
        now writes a single verb line through ``live_contracts.write_guardian_request``
        (like the M59+ verbs), so line 0 is always the verb token and the reason
        line is optional (absent → ``"request"``).
        """
        request_file = live_contracts.guardian_request_file()
        while not self._stop.is_set():
            # Issue #56 (C2): wake early when a request lands so an e-stop is
            # not held for the full 1 s tick + reconcile work. Cheap: one stat()
            # per REQUEST_POLL_FAST_S.
            deadline = time.monotonic() + 1.0
            while not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._stop.wait(min(self.REQUEST_POLL_FAST_S, remaining)):
                    break
                try:
                    if request_file.exists():
                        break
                except OSError:
                    pass
            if self._stop.is_set():
                continue
            # Take the whole queue under the writers' flock (no lost / doubled
            # verbs), then run any e-stop BEFORE the reconcile work below.
            try:
                verbs = live_contracts.prioritise_requests(
                    live_contracts.drain_guardian_requests(request_file))
            except Exception:
                log.exception("request drain failed")
                verbs = []
            killed_in_batch = False
            while verbs and verbs[0][0] in live_contracts.PRIORITY_VERBS:
                action, arg = verbs.pop(0)
                if action == live_contracts.VERB_KILL_MOTORS:
                    killed_in_batch = True
                try:
                    self._handle_request_verb(action, "request", arg=arg)
                except Exception:
                    log.exception("priority verb %r failed", action)
            # Issue #54: the e-stop jumps the queue, so an ``enable_motors``
            # drained in the same batch would otherwise lift a kill that was
            # requested AFTER it. A kill in the batch wins; drop the re-enable.
            verbs = self._drop_reenable_after_kill(
                verbs, killed_in_batch=killed_in_batch)
            # Conversation never outside Active; wake-word only in Sleep.
            try:
                self._enforce_conversation_active_only()
            except Exception:
                log.debug("enforce conversation gate failed", exc_info=True)
            try:
                self._reconcile_statue()
            except Exception:
                log.debug("statue reconcile failed", exc_info=True)
            try:
                self._reconcile_wake_word_sleep_only()
            except Exception:
                log.debug("enforce wake-word sleep-only failed", exc_info=True)
            try:
                self._reconcile_camera_stream()
            except Exception:
                log.debug("camera_stream reconcile failed", exc_info=True)
            try:
                self._reconcile_urgent_notify_wake()
            except Exception:
                log.debug("urgent notify wake reconcile failed", exc_info=True)
            # Queue-aware: process every remaining verb in FIFO order. Rapid
            # WebUI sequences (exit_guard → wake → terminate_conv) must not
            # last-writer-wins drop earlier verbs.
            for action, arg in verbs:
                try:
                    self._handle_request_verb(action, "request", arg=arg)
                except Exception:
                    log.exception(
                        "request verb %r failed; continuing queue", action
                    )

    # ---- look-at / live camera one-shots --------------------------------

    LOOK_AT_TIMEOUT_S = 130.0
    LOOK_AT_YAW_CLAMP = 0.85
    LOOK_AT_SETTLE_S = 0.55

    def _handle_capture_verb(self) -> None:
        """Publish one live JPEG. No motors. Best-effort."""
        try:
            from ..behaviours import camera_stream
            if not camera_stream.enabled():
                log.info("capture verb ignored — camera stream off")
                return
        except Exception:
            pass
        if self._sleeping():
            return
        try:
            jpeg = self._grab_live_jpeg()
            if jpeg and self._publish_camera_frame(jpeg):
                log.info("capture verb: published %d-byte frame", len(jpeg))
            else:
                log.warning("capture verb: no frame")
        except Exception:
            log.exception("capture verb failed")

    def _handle_reset_head_verb(self) -> None:
        """Level the head in the current lifecycle. Never raises into the poll loop.

        Sleep: wake body-only, then pose. Guard: same shared handle as patrol
        (operator interrupt). Awake: cancel in-flight goto, then level pose.
        """
        from ..core.motor_nudge import write_pose, zero_pose
        if self._motor_estop.is_set():
            log.info("reset_head: blocked by e-stop")
            return
        if self._sleep_locked():
            self._note_sleep_lock_block("reset_head")
            return
        try:
            write_pose(zero_pose())
            self._nudge_pose = zero_pose()
        except Exception:
            pass
        if self.state.current == State.SLEEPING:
            try:
                self.wake(reason="reset_head", start_conversation=False)
            except Exception:
                log.warning("reset_head: wake failed", exc_info=True)
                return
        reachy = self._reachy
        if reachy is None:
            log.info("reset_head: no robot handle — desire path will play it")
            return
        # Issue #54 — go through the subconscious so its torque bookkeeping
        # stays true (a direct enable left it "resting" with torque on, so the
        # Statue rest never re-armed). Direct enable only without a service.
        if not self._ensure_motors_energized("reset_head", timeout_s=6.0):
            try:
                enable = getattr(reachy, "enable_motors", None)
                if callable(enable) and self._subconscious is None:
                    enable()
            except Exception:
                pass
        for name in ("cancel_all_goto", "stop_goto", "cancel_goto", "stop_move"):
            fn = getattr(reachy, name, None)
            if callable(fn):
                try:
                    fn()
                    break
                except Exception:
                    pass
        pose = self._guard_head_pose(pitch_deg=0.0, yaw_deg=0.0)
        try:
            # body_yaw=None: level the head without re-centring the torso
            # (issue #54).
            if pose is not None:
                reachy.goto_target(head=pose, duration=0.8, body_yaw=None)
            else:
                from reachy_mini.utils import create_head_pose  # type: ignore
                reachy.goto_target(
                    head=create_head_pose(pitch=0.0, yaw=0.0, degrees=True),
                    duration=0.8, body_yaw=None)
            log.info("reset_head: leveled")
        except Exception:
            log.warning("reset_head: goto_target failed", exc_info=True)

    def _handle_nudge_verb(self, arg: str) -> None:
        """Puppet joint nudge. Never raises into the request poll loop.

        Accumulates relative degrees, then one ``goto_target`` (head pose +
        base yaw + antennas). E-stop / no robot / sleep → no-op. Guard: the
        patrol owns motors; a one-shot still uses the shared handle so the
        operator can pose, then the next pan overwrites.
        """
        from ..core.motor_nudge import clamp, parse_arg, world_look_yaw_deg, zero_pose
        parsed = parse_arg(arg)
        if parsed is None:
            log.warning("nudge: bad arg %r", arg)
            return
        if self._motor_estop.is_set():
            log.info("nudge: blocked by e-stop")
            return
        if self.state.current == State.SLEEPING:
            log.info("nudge: ignored — sleeping")
            return
        reachy = self._reachy
        if reachy is None:
            log.info("nudge: no robot handle")
            return
        # Issue #54 — out of a Statue rest, torque up before the direct goto.
        self._ensure_motors_energized("nudge", timeout_s=6.0)
        joint, delta = parsed
        pose = getattr(self, "_nudge_pose", None) or zero_pose()
        pose[joint] = clamp(joint, float(pose.get(joint, 0.0)) + delta)
        self._nudge_pose = pose
        from ..core.motor_nudge import (
            antennas_only_goto_kwargs, antennas_to_sdk, is_antenna_joint, note_last_joint,
        )
        note_last_joint(joint)
        # Antenna-only nudges must not move Stewart head / body yaw.
        if is_antenna_joint(joint):
            kw = antennas_only_goto_kwargs(pose, duration=0.35)
        else:
            yaw_rad = math.radians(pose["body_yaw"])
            if _guard_body_yaw_inverted():
                yaw_rad = -yaw_rad
            kw = {"body_yaw": yaw_rad, "duration": 0.35}
            try:
                from reachy_mini.utils import create_head_pose  # type: ignore
                look_yaw = world_look_yaw_deg(pose)
                try:
                    kw["head"] = create_head_pose(
                        pitch=pose["head_pitch"], yaw=look_yaw,
                        roll=pose["head_roll"], degrees=True)
                except TypeError:
                    kw["head"] = create_head_pose(
                        pitch=pose["head_pitch"], yaw=look_yaw,
                        degrees=True)
            except Exception:
                log.debug("nudge: create_head_pose failed", exc_info=True)
            # SDK antennas = [right, left]; +deg = raise (right motor negated).
            kw["antennas"] = antennas_to_sdk(pose)
        try:
            if not is_antenna_joint(joint):
                set_yaw = getattr(reachy, "set_target_body_yaw", None)
                yaw_rad = kw.get("body_yaw")
                if callable(set_yaw) and joint == "body_yaw" and yaw_rad is not None:
                    try:
                        set_yaw(yaw_rad)
                    except Exception:
                        pass
            reachy.goto_target(**kw)
            log.info("nudge: %s %+0.1f° → %s=%.1f°",
                     joint, delta, joint, pose[joint])
        except Exception:
            log.warning("nudge: goto_target failed", exc_info=True)

    def _handle_look_at_verb(self, query: str) -> None:
        """Dispatch POST /look_at. Never raises into the request poll loop."""
        q = (query or "").strip()
        if not q:
            live_contracts.write_look_at_result({
                "ok": False, "reason": "empty_query", "query": "",
            })
            return
        if self._motor_estop.is_set():
            live_contracts.write_look_at_result({
                "ok": False, "reason": "estop", "query": q,
            })
            return
        if self.state.current == State.SLEEPING:
            live_contracts.write_look_at_result({
                "ok": False, "reason": "sleeping", "query": q,
            })
            return
        if self._reachy is None:
            live_contracts.write_look_at_result({
                "ok": False, "reason": "no_robot", "query": q,
            })
            return
        if self._guard_mode_active:
            # Patrol owns motors — do not second-drive. Queue for the
            # next sweep step (on_look_at runs on the patrol thread).
            ok = live_contracts.write_look_at_request(q)
            live_contracts.write_look_at_result({
                "ok": False, "accepted": ok,
                "reason": "queued_for_patrol" if ok else "queue_failed",
                "query": q, "status": "pending" if ok else "failed",
            })
            if ok:
                log.info("look_at: guard engaged — queued %r for patrol", q)
            return
        # Off the request-poll thread so a slow detector cannot wedge e-stop.
        if self._look_at_thread is not None and self._look_at_thread.is_alive():
            live_contracts.write_look_at_result({
                "ok": False, "reason": "busy", "query": q,
            })
            return
        self._look_at_cancel.clear()
        t = threading.Thread(
            target=self._look_at_oneshot, args=(q,),
            name="look-at-oneshot", daemon=True,
        )
        self._look_at_thread = t
        t.start()

    def _look_at_patrol_oneshot(self, query: str) -> None:
        """Patrol-thread look-at (Guard owns motors)."""
        self._look_at_oneshot(query, via_patrol=True)

    def _look_at_oneshot(self, query: str, *, via_patrol: bool = False) -> None:
        """Current frame, then a yaw/pitch seek, then centre. Writes result."""
        from ..guard import look_at as look_mod

        q = (query or "").strip()
        started = time.monotonic()
        paused_here = False
        looks_tried = 0
        try:
            if not via_patrol:
                if not self._lifecycle_lock.acquire(blocking=False):
                    self._look_at_finish(q, ok=False, reason="busy")
                    return
                try:
                    if (self._guard_motor_paused or self._guard_mode_active
                            or self._antenna_indicator_busy or self._look_at_aborted()
                            or self._motor_estop.is_set()):
                        self._look_at_finish(q, ok=False, reason="busy")
                        return
                    # Wake through the ordinary owner before pausing that owner.
                    self._ensure_motors_energized("look_at", timeout_s=6.0)
                    self._look_at_busy = True
                    paused_here = True
                finally:
                    self._lifecycle_lock.release()
                if not self._wait_subconscious_motor_idle(2.0):
                    self._look_at_finish(q, ok=False, reason="motor_busy")
                    return
            if self._motor_estop.is_set():
                self._look_at_finish(q, ok=False, reason="estop")
                return
            if not via_patrol and self._look_at_aborted():
                self._look_at_finish(q, ok=False, reason="cancelled")
                return

            # Exclusive RAM: unload wake models before the ~3 GB World load.
            # Look-at suspends Statue; the poll loop resumes it afterwards.
            self._drop_statue("look-at")
            self._record_mode("look_at")
            try:
                self._prepare_vision_budget()
            except Exception:
                log.debug("look_at: vision budget failed (non-fatal)",
                          exc_info=True)

            # Kick YOLO-World now so a current-frame miss can wait + seek.
            try:
                look_mod.infer_world  # attribute exists
                look_mod._kick_world_load()
            except Exception:
                pass

            live_contracts.write_look_at_result({
                "ok": False, "reason": "seeking", "status": "seeking",
                "query": q, "look": 0, "pitch": "current",
                "image_url": "/camera/latest.jpg",
            })

            hit, fw, fh = self._look_at_try_frame(q, look_mod)
            looks_tried = 1
            # Do not sweep until the open-vocab model is up — otherwise we
            # race through every look with empty detections.
            if hit is None and (
                look_mod.world_loading() or not look_mod.world_ready()
            ):
                live_contracts.write_look_at_result({
                    "ok": False, "reason": "seeking", "status": "seeking",
                    "query": q, "look": 0, "pitch": "loading_detector",
                    "image_url": "/camera/latest.jpg",
                })
                self._look_at_wait_world(look_mod, started, budget_s=25.0)
                hit, fw, fh = self._look_at_try_frame(q, look_mod)

            if hit is None and look_mod.seek_enabled():
                for look in look_mod.seek_plan():
                    if self._motor_estop.is_set():
                        self._look_at_finish(q, ok=False, reason="estop",
                                             looks=looks_tried)
                        return
                    if not via_patrol and self._look_at_aborted():
                        self._look_at_finish(q, ok=False, reason="cancelled",
                                             looks=looks_tried)
                        return
                    if time.monotonic() - started > self.LOOK_AT_TIMEOUT_S:
                        self._look_at_finish(q, ok=False, reason="timeout",
                                             looks=looks_tried, fw=fw, fh=fh)
                        return
                    yaw = float(look["yaw"])
                    pitch = look["pitch"]
                    looks_tried += 1
                    live_contracts.write_look_at_result({
                        "ok": False, "reason": "seeking", "status": "seeking",
                        "query": q, "look": looks_tried,
                        "yaw": yaw, "pitch": pitch,
                        "image_url": "/camera/latest.jpg",
                    })
                    log.info("look_at: seek look=%d yaw=%.2f pitch=%s",
                             looks_tried, yaw, pitch)
                    if not self._look_at_goto(yaw, pitch):
                        continue
                    time.sleep(self.LOOK_AT_SETTLE_S)
                    hit, fw, fh = self._look_at_try_frame(q, look_mod)
                    if hit is not None:
                        break

            if hit is None:
                reason = "not_found"
                if look_mod.world_loading() and not look_mod.world_ready():
                    reason = "loading_detector"
                self._look_at_finish(
                    q, ok=False, reason=reason, looks=looks_tried,
                    fw=fw, fh=fh, extra={
                        "world_available": look_mod.world_available(),
                        "world_ready": look_mod.world_ready(),
                    })
                return

            if not via_patrol and self._look_at_aborted():
                self._look_at_finish(q, ok=False, reason="cancelled",
                                     looks=looks_tried)
                return
            cx, cy = look_mod.frame_center(hit.bbox)
            off = look_mod.horiz_offset(cx, fw)
            self._apply_look_at_hit(hit, cx, cy, fw, off)
            if time.monotonic() - started < self.LOOK_AT_TIMEOUT_S:
                time.sleep(0.35)
                _frame2, jpeg2 = self._grab_live_frame()
                if jpeg2:
                    self._publish_camera_frame(jpeg2)
            self._look_at_finish(
                q, ok=True, reason="centered", looks=looks_tried,
                fw=fw, fh=fh, extra={
                    "label": hit.label,
                    "source": hit.source,
                    "confidence": hit.confidence,
                    "bbox": list(hit.bbox),
                    "cx": cx, "cy": cy,
                    "offset_x": off,
                    "via_patrol": via_patrol,
                    "sought": looks_tried > 1,
                })
            log.info(
                "look_at: centered on %r (%s conf=%.2f bbox=%s off=%.2f looks=%d)",
                q, hit.label, hit.confidence, hit.bbox, off, looks_tried,
            )
        except Exception:
            log.exception("look_at oneshot failed (query=%r)", q)
            self._look_at_finish(q, ok=False, reason="error", looks=looks_tried)
        finally:
            if paused_here:
                self._look_at_busy = False

    def _look_at_aborted(self) -> bool:
        """Issue #54 — cancelled (sleep / e-stop) or no longer awake."""
        return (self._look_at_cancel.is_set()
                or self._stop.is_set()
                or self.state.current == State.SLEEPING)

    def _look_at_try_frame(self, query: str, look_mod):
        """Grab + publish + locate. Returns (hit|None, fw, fh)."""
        frame, jpeg = self._grab_live_frame()
        if jpeg:
            self._publish_camera_frame(jpeg)
        if frame is None:
            return None, 1280, 720
        try:
            fh, fw = int(frame.shape[0]), int(frame.shape[1])
        except Exception:
            fh, fw = 720, 1280
        try:
            hit = look_mod.locate_in_frame(frame, query, jpeg=jpeg)
        except Exception:
            log.warning("look_at: locate raised", exc_info=True)
            hit = None
        return hit, fw, fh

    def _look_at_wait_world(self, look_mod, started: float, *, budget_s: float) -> None:
        deadline = min(started + self.LOOK_AT_TIMEOUT_S,
                       time.monotonic() + max(0.0, budget_s))
        while time.monotonic() < deadline:
            if self._look_at_aborted():
                return
            if look_mod.world_ready() or look_mod.world_available() is False:
                return
            if not look_mod.world_loading() and not look_mod.world_ready():
                return
            time.sleep(0.4)

    def _look_at_goto(self, yaw: float, pitch) -> bool:
        """Cooperative pan+nod. False if e-stop / no robot / goto failed."""
        reachy = self._reachy
        if reachy is None or self._motor_estop.is_set() \
                or self._look_at_cancel.is_set():
            return False
        yaw = max(-self.LOOK_AT_YAW_CLAMP, min(self.LOOK_AT_YAW_CLAMP, float(yaw)))
        self._active_target_yaw = yaw
        pose = self._guard_head_pose_for_hint(pitch)
        kw = {"body_yaw": yaw, "duration": 0.75}
        if pose is not None:
            kw["head"] = pose
        try:
            reachy.goto_target(**kw)
            return True
        except Exception:
            log.debug("look_at: seek goto failed", exc_info=True)
            return False

    def _look_at_finish(self, query: str, *, ok: bool, reason: str,
                        looks: int = 0, fw: int = 1280, fh: int = 720,
                        extra: dict | None = None) -> None:
        body = {
            "ok": ok, "reason": reason, "status": "done",
            "query": query, "looks": looks,
            "frame_w": fw, "frame_h": fh,
            "image_url": "/camera/latest.jpg",
        }
        if extra:
            body.update(extra)
        live_contracts.write_look_at_result(body)

    def _apply_look_at_hit(self, hit, cx: float, cy: float, frame_w: int,
                           offset: float) -> None:
        """look_at_image + a small clamped body pan. E-STOP still wins."""
        reachy = self._reachy
        if (reachy is None or self._motor_estop.is_set()
                or self._look_at_cancel.is_set()):
            return
        try:
            tx, ty = float(cx), float(cy)
            if _guard_body_yaw_inverted():
                tx = float(frame_w) - tx
            reachy.look_at_image(tx, ty)
        except Exception:
            log.debug("look_at: look_at_image failed", exc_info=True)
        if abs(offset) < 0.05:
            return
        # Same sense as _center_on_target: target on left (offset<0) → +app yaw.
        app_step = max(-0.14, min(0.14, -offset * 0.35))
        cur = float(getattr(self, "_active_target_yaw", 0.0) or 0.0)
        new_yaw = max(-self.LOOK_AT_YAW_CLAMP,
                      min(self.LOOK_AT_YAW_CLAMP, cur + app_step))
        self._active_target_yaw = new_yaw
        try:
            sety = getattr(reachy, "set_target_body_yaw", None)
            if callable(sety):
                sety(new_yaw)
            reachy.goto_target(body_yaw=new_yaw, duration=0.7)
        except Exception:
            log.debug("look_at: body pan failed", exc_info=True)

    def _grab_live_frame(self):
        """Return (bgr_frame | None, jpeg_bytes | None). Never raises."""
        reachy = self._reachy
        if reachy is None:
            return None, None
        try:
            from ..subconscious.service import hold_media
            hold_media(3.0)
        except Exception:
            pass
        try:
            media = getattr(reachy, "media", None)
            frame = media.get_frame() if media is not None else None
        except Exception:
            log.debug("look_at: get_frame failed", exc_info=True)
            try:
                from ..subconscious.service import reset_media_hold
                reset_media_hold()
            except Exception:
                pass
            return None, None
        if frame is None:
            return None, None
        from ..guard.look_at import encode_jpeg
        return frame, encode_jpeg(frame)

    def _grab_live_jpeg(self) -> bytes | None:
        _frame, jpeg = self._grab_live_frame()
        return jpeg

    def _handle_request_verb(self, action: str, reason: str = "request",
                             *, arg: str | None = None) -> None:
        """Dispatch a single control verb. Never raises (caller is the loop)."""
        try:
            if action == live_contracts.VERB_SLEEP_FOR:
                seconds = timed_sleep.parse_duration(arg)
                if seconds is None or not self._sleep_for(seconds):
                    log.warning("timed sleep request refused")
            elif action == live_contracts.VERB_SLEEP:
                # Issue #62 — ``sleep:plain`` (voice default) does NOT set the
                # sleep lock; ``sleep:lock`` ("lock sleep") does; a bare
                # ``sleep`` (WebUI Sleep button) keeps locking as before.
                _sa = (arg or "").strip().lower()
                if _sa in ("plain", "nolock", "voice"):
                    self.sleep(reason="voice")
                elif _sa in ("quiet", "schedule"):
                    # Sleep (quiet) window start: scheduled lock, no speech.
                    self.sleep(reason="schedule:window-start")
                elif _sa in ("lock", "voice-lock"):
                    self.sleep(reason="request:voice-lock")
                else:
                    self.sleep(reason=f"request:{reason}")
            elif action == live_contracts.VERB_STATUE_REST:
                result = self.request_statue_rest(reason)
                if isinstance(result, tuple):
                    ok, why = result
                else:
                    ok, why = bool(result), "refused"
                if not ok:
                    log.info("statue_rest verb refused: %s", why)
            elif action == live_contracts.VERB_WAKE:
                # wake / wake:no_conv / wake:puppet — body-only for Puppet
                # tools pad (motors up, no chat). Default starts conversation
                # (Active tab / legacy /wake).
                # wake:statue (issue #48) — WebUI Statue pad: motors up, no
                # chat, then wait in Statue for a wave / wake-word.
                # wake:statue_rest / rest / motors_off (issue #89) — motors-off
                # Statue rest; do NOT take the motors-on wake path.
                arg_l = (arg or "").lower()
                if arg_l in live_contracts.STATUE_REST_WAKE_ARGS:
                    result = self.request_statue_rest(reason)
                    if isinstance(result, tuple):
                        ok, why = result
                    else:
                        ok, why = bool(result), "refused"
                    if not ok:
                        log.info("wake:%s refused: %s", arg_l, why)
                    return
                statue = arg_l == "statue"
                body_only = statue or arg_l in (
                    "no_conv", "noconv", "puppet", "body",
                )
                if body_only and not statue:
                    # Explicit Puppet / body-only: Statue is no longer home.
                    self._wait_in_statue = False
                    self._leave_statue(f"wake:{arg_l}")
                # Deliberate operator/user wake — clears the sleep lock.
                self.wake(
                    reason=f"request:{reason}",
                    start_conversation=not body_only,
                    deliberate=True,
                )
                if body_only:
                    # Ensure chat is down even if it was already running.
                    self._stop_conversation(reason=f"wake_body_only:{arg}")
                    self._record_mode("webui")
                if statue:
                    self._wait_in_statue = True
                    if self._statue_wait_allowed():
                        self._enter_statue("webui")
            elif action == live_contracts.VERB_SLEEP_UNLOCK:
                self._sleep_unlock(reason=reason)
            elif action == live_contracts.VERB_KILL_MOTORS:
                self.kill_motors(reason=f"request:{reason}")
            elif action == live_contracts.VERB_ENABLE_MOTORS:
                self.enable_motors(reason=f"request:{reason}")
            elif action == live_contracts.VERB_TERMINATE_CONV:
                self.terminate_conv(reason=f"request:{reason}")
            elif action == live_contracts.VERB_HANDOFF_REALTIME:
                self._restart_conversation(reason="handoff_realtime")
            elif action == live_contracts.VERB_SIMULATE_WAKE:
                # M71: operator-simulated wake-word — run the full wake path
                # for the requested model (arg), score=1.0 as if mic-detected.
                # Sleep lock (docs/SLEEP_LOCK.md): ``simulate_wake:<model>,force``
                # (or ``simulate_wake:force``) is a deliberate wake and clears
                # the lock; a plain sim respects it (via _on_wake_event).
                parts = [t.strip() for t in (arg or "").split(",") if t.strip()]
                forced = any(t.lower() == "force" for t in parts)
                parts = [t for t in parts if t.lower() != "force"]
                arg = parts[0] if parts else None
                if forced and self._clear_sleep_lock(f"simulate_wake:{arg}"):
                    self._publish_state()
                model = arg or (self.wake_models[0] if self.wake_models else "okay_nabu")
                # M91: faithfulness — a sim wake bypasses the audio listener,
                # so without this it could wake the robot DURING the M89 hard
                # lockout (~10 s after sleep) that a REAL audio wake can never
                # cross. Honour the same lockout here: if the listener reports
                # wake hard-locked, DROP the sim. Only the hard lockout blocks
                # it — the low-sensitivity plateau does not, since a score=1.0
                # clears any raised threshold exactly like a clear real
                # utterance. Best-effort: never wedge the sim button.
                if self._wake_hard_locked():
                    # Armed realtime target (hey_mycroft) is exempt: the arm
                    # window lifts that model's post-sleep lockout so the
                    # button path is startable. Other models stay locked.
                    try:
                        from ..conversation import realtime_guard as _rt_guard
                        if _rt_guard.wants_realtime_chat(model):
                            log.info("simulate_wake %s: lockout lifted "
                                     "(realtime test armed)", model)
                        else:
                            log.info("simulate_wake suppressed: sleep lockout active")
                            return
                    except Exception:
                        log.info("simulate_wake suppressed: sleep lockout active")
                        return
                if self._estop_latched():
                    # Issue #54 — a simulated wake WORD obeys the same
                    # e-stop disarm as the real listener.
                    log.info("simulate_wake suppressed: e-stop latched")
                    return
                self._on_wake_event(model, score=1.0, simulated=True)
            elif action == live_contracts.VERB_ENTER_GUARD:
                # Idempotent for state, but for explicit UI clicks on the Guard
                # tab we still want to re-trigger the entry animation/gesture
                # even if already in guard mode.
                # force=True: UI must not be silently ignored mid-conversation
                # (LISTENING/…); voice path still uses force=False.
                if not self._guard_mode_active:
                    self._handle_guard_wake("webui", force=True)
                else:
                    log.info("enter_guard verb: guard already active — re-triggering entry animation for UI click")
                    try:
                        self._enqueue_announce_desire(
                            "Entering guard mode. I'll keep watch.",
                            reason="guard", with_primitive=True,
                        )
                    except Exception:
                        log.debug("replay guard entry announce failed (non-fatal)", exc_info=True)
            elif action == live_contracts.VERB_EXIT_GUARD:
                # Idempotent exit: mirror enter_guard — only toggle if active.
                if self._guard_mode_active:
                    self._handle_guard_wake("webui")
                else:
                    log.info("exit_guard verb: guard not active, no-op")
            elif action == live_contracts.VERB_LOOK_AT:
                self._handle_look_at_verb(arg or "")
            elif action == live_contracts.VERB_CAPTURE:
                self._handle_capture_verb()
            elif action == live_contracts.VERB_NUDGE:
                self._handle_nudge_verb(arg or "")
            elif action == live_contracts.VERB_RESET_HEAD:
                self._handle_reset_head_verb()
            else:
                log.warning("unknown guardian request action: %r", action)
        except Exception:
            log.exception("handling verb %r failed", action)

    # ---- M59.4 / M59.5 e-stop verbs -------------------------------------

    def kill_motors(self, reason: str = "manual") -> bool:
        """M59.4 — disable motors NOW with NO goto_sleep animation.

        Live bug (2026-07-12): e-stop only signalled the subconscious. When
        SLEEPING (subconscious torn down) or Guard owned antennas, kill was a
        no-op — antennas kept receiving ``set_target`` from the patrol mic tick
        / exit-stow and vibrated after "Terminate motors".

        Now:
          1. Raise ``_motor_estop`` so patrol stops antenna/body writes.
          2. Signal the guard patrol thread to exit immediately.
          3. Signal subconscious if it is up.
          4. Call ``disable_motors()`` on the shared Reachy handle if present
             (covers no-subconscious / wedged-patrol cases).
          5. Clear the desires queue.

        Lifecycle state is unchanged (motor e-stop ≠ sleep).
        """
        log.warning("kill_motors verb (reason=%s): e-stop — stop writers + disable",
                    reason)
        ok = False
        # 1) Freeze all motor-writing paths (patrol antennas, pans, finally).
        self._motor_estop.set()
        try:
            self._anim_handoff.abort("estop")
        except Exception:
            log.debug("anim-handoff abort on e-stop failed", exc_info=True)
        # …and persist it so a guardian restart / reboot keeps it latched.
        estop_latch.latch(reason=f"kill_motors:{reason}")
        # E-stop excludes Statue (no wave/wake-word chat while frozen).
        self._drop_statue("estop")
        # Issue #54 — and the wake word: a false hit used to clear the e-stop
        # and re-energise. Stays disarmed until enable_motors.
        self._disarm_wake_word()
        # Abort an in-flight look-at (its writes are e-stop gated anyway).
        self._look_at_cancel.set()
        # 2) Stop guard patrol ASAP (it is the antenna driver in Guard).
        try:
            self._guard_stop.set()
            if self._guard_mode_active:
                # Soft clear: loop exits on _guard_stop / _guard_mode_active.
                # Avoid full _exit_guard_mode (announce + stow motors) under e-stop.
                self._guard_mode_active = False
                self._guard_suppress_ambient = False
                self._guard_locked_on = False
                self._guard_tracked_label = None
                try:
                    self._publish_guard_state(False)
                except Exception:
                    pass
                ok = True
                log.warning("kill_motors: guard patrol signalled stop (no antenna stow)")
        except Exception:
            log.exception("kill_motors: guard stop failed (non-fatal)")
        # 3) Subconscious motor-owner path (when awake).
        subc = self._subconscious
        if subc is not None:
            try:
                subc.request_kill_motors()
                ok = True
            except Exception:
                log.exception("kill_motors: request_kill_motors raised")
        # 4) Direct disable on shared handle — required when subconscious is
        # gone (SLEEPING) or patrol was the only writer. Retry + antenna IDs
        # (live: disable can fail mid-reconnect with ConnectionError while
        # wake_up still re-torques antennas).
        reachy = self._reachy
        if reachy is not None:
            try:
                cancel = getattr(reachy, "cancel_move", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception:
                        pass
                dis = getattr(reachy, "disable_motors", None)
                if callable(dis):
                    for attempt in range(3):
                        try:
                            dis()
                            ok = True
                            log.warning(
                                "kill_motors: disable_motors() on shared handle "
                                "(attempt %d)", attempt + 1)
                            break
                        except Exception:
                            log.warning(
                                "kill_motors: shared disable attempt %d failed",
                                attempt + 1, exc_info=True)
                            time.sleep(0.15)
                    try:
                        dis(ids=["left_antenna", "right_antenna"])
                        ok = True
                        log.warning(
                            "kill_motors: antenna torque-off on shared handle")
                    except Exception:
                        log.debug(
                            "kill_motors: antenna-only disable failed",
                            exc_info=True)
            except Exception:
                log.exception("kill_motors: shared-handle disable_motors failed")
        # 5) Drop any queued motion that would re-energize after e-stop.
        try:
            self.queue.clear()
            ok = True
        except Exception:
            log.exception("kill_motors: queue clear failed")
        try:
            from ..subconscious import motor_state
            motor_state.write_motors_resting()
        except Exception:
            log.debug("kill_motors: write_motors_resting failed", exc_info=True)
        if not ok:
            log.warning("kill_motors: no motor handle and no subconscious — "
                        "nothing to disable")
        try:
            self._publish_state()
        except Exception:
            log.debug("kill_motors: publish failed", exc_info=True)
        self._record_mode("estop")
        return ok

    def terminate_conv(self, reason: str = "manual") -> bool:
        """M59.5 — kill the conversation process, then re-arm the wakeword.

        Reads the conv PID from the live-contracts pidfile and sends SIGTERM
        (tolerating a missing PID or an already-dead process). Then ensures
        the guardian is in a listening/wakeword-armed state and publishes it,
        so the user can immediately re-summon by voice. The wake-word listener
        itself is always alive; this just normalises the lifecycle state and
        re-publishes wake_word_armed=True.
        """
        log.warning("terminate_conv verb (reason=%s)", reason)
        # Folded in-process conv (M62): stop the hook thread. systemd/PID
        # path below still covers the separate conversation service.
        self._stop_conversation(reason=f"terminate_conv:{reason}")
        pid = live_contracts.read_conv_pid()
        if pid is None:
            log.warning("terminate_conv: no conv PID on file; nothing to kill")
        else:
            try:
                os.kill(pid, signal.SIGTERM)
                log.warning("terminate_conv: sent SIGTERM to conv pid=%d", pid)
            except ProcessLookupError:
                log.info("terminate_conv: conv pid=%d already gone", pid)
            except Exception:
                log.exception("terminate_conv: os.kill(%s) failed", pid)
        # Wake-word is Sleep-only. If still awake after hang-up, stay disarmed
        # (operator re-summons from Sleep via voice, or Active via WebUI).
        # If already SLEEPING, arm so the mic path back to Active works.
        if self.state.current == State.SLEEPING:
            self._arm_wake_word()
        else:
            self._disarm_wake_word()
        # Normalise mid-interaction → IDLE (awake, no open-mic wake-word).
        try:
            cur = self.state.current
            if cur == State.SLEEPING:
                pass
            elif cur != State.IDLE:
                self.state.transition(State.IDLE, reason=f"terminate_conv:{reason}")
        except Exception:
            log.exception("terminate_conv: state normalise failed")
        # Statue is the home posture (issue #48): hang-up goes straight back
        # to waiting for a wave or a wake-word.
        if self._wait_in_statue and self._statue_wait_allowed():
            self._enter_statue(f"hang-up:{reason}")
        self._publish_state()
        self._record_mode("chat_end")
        return True

    # ---- M55.2 wake-greeting cache --------------------------------------

    def _schedule_wake_ack_retry(self) -> None:
        """Retry network wake-ack synth in the background (issue #159).

        Single-flight: one retry thread at a time, cap 3. An in-flight
        retry queues the next instead of dropping it, so they run one
        after another.
        """
        n = int(getattr(self, "_wake_ack_network_retries", 0) or 0)
        if n >= 3:
            return
        if getattr(self, "_wake_ack_retry_pending", False):
            self._wake_ack_retry_queued = True
            return
        self._wake_ack_retry_pending = True
        self._wake_ack_retry_queued = False
        self._wake_ack_network_retries = n + 1
        threading.Thread(
            target=self._retry_wake_ack_network,
            name="guardian-wake-ack-retry",
            daemon=True,
        ).start()

    def _retry_wake_ack_network(self) -> None:
        try:
            time.sleep(2.0)
            self._prebuild_wake_cache_worker()
        except Exception:
            log.debug("wake-ack network retry failed", exc_info=True)
        finally:
            self._wake_ack_retry_pending = False
            if getattr(self, "_wake_ack_retry_queued", False):
                self._wake_ack_retry_queued = False
                self._schedule_wake_ack_retry()

    def _prebuild_wake_cache_worker(self) -> None:
        """Background thread: synth every WAKE_GREETING under the configured
        network TTS model/seed (issue #159). Piper only when network synth
        fails. Guard alerts stay on the system/on-device voice.

        Tolerant of every failure mode: missing engine, voice load failure,
        disk-write failure. The motion executor falls through to live synth
        on cache miss.
        """
        try:
            from ..tts.engines import (
                get_engine,
                network_configured,
                resolve_announce_voice,
            )
            from ..tts.network_config import configured_tts_model, network_seed

            want_network = False
            try:
                want_network = bool(network_configured())
            except Exception:
                want_network = False

            engine_id, eng = (
                get_engine("network") if want_network else get_engine("piper")
            )
            if want_network and engine_id != "network":
                engine_id, eng = get_engine("piper")
                want_network = False

            if engine_id == "network":
                voice = resolve_announce_voice(engine_id="network", explicit=None)
            else:
                try:
                    voice = current_persona().voice
                except Exception:
                    log.exception(
                        "wake-cache: could not resolve current persona; aborting prebuild")
                    return
                voice = resolve_announce_voice(
                    engine_id=engine_id, explicit=voice)

            used_engine = engine_id
            model = configured_tts_model() if engine_id == "network" else "-"
            seed = network_seed() if engine_id == "network" else "-"

            def _synth_with(engine, text: str, vid: str):
                return engine.synthesize_to_wav(text, voice=vid)

            def _synth(text: str, vid: str):
                return _synth_with(eng, text, vid)

            cache_phrases = tuple(WAKE_GREETINGS)
            try:
                from ..expression.think_cue import FILLER_PHRASES
                cache_phrases = cache_phrases + tuple(FILLER_PHRASES)
            except Exception:
                log.debug("wake-cache: think-cue fillers unavailable",
                          exc_info=True)
            log.info(
                "wake-cache prebuild starting (engine=%s voice=%s model=%s "
                "seed=%s, %d phrases)",
                engine_id, voice, model, seed, len(cache_phrases),
            )
            built = _wake_cache.prebuild_wake_cache(
                cache_phrases, voice, synth_fn=_synth) or {}
            if engine_id == "network" and len(built) < len(cache_phrases):
                piper_id, peng = get_engine("piper")
                pvoice = resolve_announce_voice(
                    engine_id=piper_id, explicit=None)
                missing = [p for p in cache_phrases if (p, voice) not in built]
                log.warning(
                    "wake-cache: network synth missed %d phrase(s); "
                    "piper fallback engine=%s voice=%s",
                    len(missing), piper_id, pvoice,
                )
                # Cache under the network voice so the executor lookup hits.
                _wake_cache.prebuild_wake_cache(
                    missing, voice,
                    synth_fn=lambda text, vid, _e=peng, _pv=pvoice: (
                        _synth_with(_e, text, _pv)),
                )
                used_engine = "piper"
                self._schedule_wake_ack_retry()
            elif engine_id == "network":
                self._wake_ack_network_retries = 0

            self._last_prebuilt_voice = voice
            self._last_prebuilt_fp = _wake_cache.ack_config_fingerprint()
            self._last_prebuilt_engine = used_engine
            log.info("wake-cache prebuild engine used=%s", used_engine)
            # Guard alerts stay on the system/on-device voice (not the
            # wake greeting). Rebuild with piper rather than the greet engine.
            try:
                self._prebuild_guard_alert_cache()
            except Exception:
                log.exception("guard-cache prebuild failed (degraded; "
                              "lock-on will pay live-synth if needed)")
        except Exception:
            log.exception("wake-cache prebuild worker crashed (degraded; "
                          "first wakes will pay live-synth latency)")

    def _prebuild_guard_alert_cache(self, *, synth_fn=None) -> None:
        """Synth the current guard phrase bank under the system voice."""
        from ..tts import guard_cache as gcache
        from ..tts.announce_policy import system_capability_announce_voice
        from ..tts.engines import get_engine

        voice = system_capability_announce_voice()
        if not voice:
            return
        if synth_fn is None:
            _engine_id, eng = get_engine("piper")
            synth_fn = lambda text, vid, _e=eng: _e.synthesize_to_wav(text, voice=vid)
        phrases = gcache.cached_alert_phrases()
        gcache.ensure_cached(phrases, voice, synth_fn=synth_fn)
        self._last_guard_alert_fp = gcache.fingerprint(phrases, voice)

    def ensure_guard_alert_cache(self) -> bool:
        """Rebuild missing guard WAVs if phrases or system voice changed.

        Called on boot (via the wake-cache worker) and again just before
        guard engage so a settings edit is picked up before the first
        lock-on. Returns True if any synth ran, False if the bank was
        already current. Failures are swallowed by the caller.
        """
        from ..tts import guard_cache as gcache
        from ..tts.announce_policy import system_capability_announce_voice

        voice = system_capability_announce_voice()
        if not voice:
            return False
        phrases = gcache.cached_alert_phrases()
        fp = gcache.fingerprint(phrases, voice)
        last = getattr(self, "_last_guard_alert_fp", None)
        if last == fp and not gcache.missing_phrases(phrases, voice):
            return False
        if not gcache.phrases_changed(voice) and not gcache.missing_phrases(
                phrases, voice):
            self._last_guard_alert_fp = fp
            return False
        log.info("guard-cache: phrase bank or voice stale — ensuring %d line(s)",
                 len(phrases))
        self._prebuild_guard_alert_cache()
        return True

    def _on_persona_changed(self, new_persona) -> None:
        """personas.on_persona_changed callback. Re-uses the lazy path."""
        try:
            self.maybe_resynth_wake_cache()
        except Exception:
            log.exception("_on_persona_changed: re-synth dispatch failed")

    def maybe_resynth_wake_cache(self) -> bool:
        """Re-synth the wake cache if TTS model, seed, or voice changed.

        Lazy re-synth: callers invoke this before serving a greeting. If the
        configured network model/seed (or piper persona voice) no longer
        matches the last prebuild, we clear + rebuild in a background
        thread. Returns True if a re-synth was kicked off.
        """
        try:
            fp = _wake_cache.ack_config_fingerprint()
            voice = fp
            try:
                voice = current_persona().voice
            except Exception:
                pass
        except Exception:
            log.debug("maybe_resynth_wake_cache: fingerprint failed", exc_info=True)
            return False
        last = getattr(self, "_last_prebuilt_fp", None)
        if last is None:
            last = getattr(self, "_last_prebuilt_voice", None)
            if last is not None and last == voice:
                return False
        if last == fp:
            return False
        log.info(
            "wake-cache: ack config changed (%s -> %s); clearing + re-synth",
            last, fp,
        )
        try:
            _wake_cache.clear_cache()
        except Exception:
            log.exception("wake-cache clear failed; continuing with rebuild anyway")
        self._last_prebuilt_fp = fp
        self._last_prebuilt_voice = voice
        threading.Thread(
            target=self._prebuild_wake_cache_worker,
            name="guardian-wake-rebuild",
            daemon=True,
        ).start()
        return True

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

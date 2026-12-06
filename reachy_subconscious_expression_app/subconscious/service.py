"""Subconscious service main loop.

Polls the desires queue every 100 ms, drains anything new, runs each
through the motion executor. Owns the ReachyMini handle exclusively
(M1.7 motor_lock).

**Auto-sleep (M6.5)**: when the queue stays empty for T_IDLE_MOTOR_SLEEP_S
the service calls `reachy.goto_sleep()` + `reachy.disable_motors()` —
motors de-energize, gravity rests the head. On the next incoming desire
the service re-energizes + plays the wake_up gesture, then processes
the desire. Saves power + motor wear, prevents "robot stares at user"
when no work is queued.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import threading
import time

from ..behaviours import antenna as antenna_mod
from ..behaviours import autosleep as autosleep_mod
from ..behaviours import power as power_mod
from ..behaviours.auto_quiet import spawn_default_controller
from ..core.motor_lock import MotorLockHeld, motor_lock
from ..notifications import drain_notifications_to_desires
from ..notifications.mqtt_sub import spawn_default_subscriber
from ..expression.primitives import default_registry
from ..conscious.conv_activity import conversation_activity_age_s
from ..core.queue import DesiresQueue
from ..core.state_paths import auto_migrate_from_tmp as _m51_auto_migrate
from . import motor_state
from .expression_llm import ExpressionLLM, make_default_llm, noop_llm
from .micro_expression import MicroExpressionEmitter
from .motion_executor import execute_desire
from .motor_watchdog import MotorWatchdog
from .state_machine import State, StateMachine

log = logging.getLogger("subconscious")

# Max puppet/express moves kept while Guard / look-at owns motors.
_HELD_MOTION_CAP = 16


def desire_has_held_motion(desire) -> bool:
    """True when a drained desire should play later, not be dropped as tts_only.

    Explicit primitives (Fire / express) and tool_call sources are held.
    Strings used by hermetic loop tests have neither and return False.
    """
    if getattr(desire, "intent", None) == "calm" and getattr(desire, "intensity", None) == 0.0:
        return False
    if getattr(desire, "primitives", None):
        return True
    return getattr(desire, "source", None) == "tool_call"


def motion_only_copy(desire):
    """Same move, no announce — we already spoke (if anything) under tts_only."""
    if hasattr(desire, "model_copy"):
        return desire.model_copy(update={
            "announce_text": None,
            "announce_voice": None,
            "announce_engine": None,
            "announce_instructions": None,
        })
    return desire


def _anim_gate_open() -> bool:
    """True when a subconscious animation may run (engaged + tracker lock)."""
    try:
        from ..guardian.orchestrator import live_guardian
        g = live_guardian()
        if g is None:
            return False
        return bool(g.anim_gate().allow)
    except Exception:
        return False


def _begin_anim_handoff(desire) -> object | None:
    """Pause tracking for this ambient desire; None if not handed off."""
    if getattr(desire, "source", None) != "ambient":
        return None
    try:
        from ..guardian.orchestrator import live_guardian
        g = live_guardian()
        if g is None:
            return None
        snap = g.anim_gate()
        dur = float(getattr(desire, "duration_hint_s", 2.0) or 2.0)
        if g._anim_handoff.start(dur, snap):
            return g
    except Exception:
        log.debug("anim-handoff start failed", exc_info=True)
    return None


def _end_anim_handoff(owner, *, abort: str | None = None) -> None:
    if owner is None:
        return
    try:
        if abort:
            owner._anim_handoff.abort(abort)
            return
        owner._anim_handoff.finish()
        now = time.monotonic()
        owner._tracker.pause(now, actual=owner._chat_track_actual_pose())
    except Exception:
        log.debug("anim-handoff finish failed", exc_info=True)


# Idle motor-sleep window. Tuned conservative: long enough that conversational
# back-and-forth doesn't disengage between turns, short enough that the robot
# doesn't sit energized while no work is happening.
T_IDLE_MOTOR_SLEEP_S = float(os.environ.get("IDLE_MOTOR_SLEEP_S", "15"))

# M62 — conversation grace. The 15 s nap re-anchors only on executed desires,
# so while the user is mid-sentence and the robot is merely *listening* (no
# gesture for 15 s) the nap would fire and announce "Going to rest" — cutting
# off a live conversation. ConvMovementBridge stamps a heartbeat at real
# conversation touchpoints (user-speech VAD edges + robot gestures); while that
# heartbeat is fresher than this window we treat the conversation as activity
# and defer the nap. Generous on purpose: a single turn can have tens of
# seconds between touchpoints (a long answer, a thoughtful pause), and the user
# wants conversation to take priority. A notification-only idle has no
# touchpoints, so it still naps after the normal 15 s.
CONV_NAP_GRACE_S = float(os.environ.get("REACHY_CONV_NAP_GRACE_S", "120"))

# M78 — transcript-driven ambient expression. The ExpressionLLM reads the live
# conversation transcript and emits ambient MotionDesires. Content-driven
# cadence: one ambient expression per this many words of NEW transcript, so HF
# cost tracks how much was actually said (nothing while quiet). A small throttle
# floor still prevents a burst when a big chunk of transcript lands at once.
EXPRESS_WORD_THRESHOLD = int(os.environ.get("EXPRESS_WORD_THRESHOLD", "100"))
EXPRESS_MIN_THROTTLE_S = float(os.environ.get("EXPRESS_MIN_THROTTLE_S", "2.0"))

# M12 — start-asleep flag. When true, the subconscious enters
# motors-at-rest immediately on boot and waits for the first desire
# (or wake-word) before energizing. Useful for "robot stays quiet until
# someone says hi" deployments. Default off; the wake-up animation is
# what tells operators the service started cleanly.
START_ASLEEP = (os.environ.get("REACHY_START_ASLEEP", "0").lower()
                in ("1", "true", "yes", "on"))

# M69 — antenna-listening pose cadence. The motor loop ticks every 100 ms
# while live (POLL_INTERVAL_S) and 0.5-1 s while motors rest (issue #82);
# that cadence must NOT drive
# antenna set_target calls — re-commanding a held XL330 pose makes it hunt
# around a stiff point. Policy lives on the antenna controller: 5 s while a
# new pose is in flight, 20 s once inside the pose deadband.
ANTENNA_UPDATE_S = antenna_mod.update_interval_s()
ANTENNA_HOLD_S = antenna_mod.hold_interval_s()

# M77 — daemon-readiness gate. The Reachy Mini daemon's SDK WebSocket
# (ws://<host>:<port>/ws/sdk) is not always accepting connections the instant
# systemd reports the unit "started": on a cold boot it lags a few seconds
# behind. The guardian unit's After=/Requires=reachy-mini-daemon only waits for
# the daemon PROCESS to start, not for the port to LISTEN — so ReachyMini()
# could hit ECONNREFUSED and crash the subconscious thread with no respawn
# (observed on the 2026-05-30 reboot: robot armed + listening but inert). We
# TCP-probe the port with backoff before connecting. A probe-then-connect
# adapts to whatever the daemon's readiness time is, unlike a fixed sleep
# (too short still races; too long slows every boot).
DAEMON_HOST = os.environ.get("REACHY_DAEMON_HOST", "localhost")
DAEMON_PORT = int(os.environ.get("REACHY_DAEMON_PORT", "8000"))
DAEMON_WAIT_TIMEOUT_S = float(os.environ.get("REACHY_DAEMON_WAIT_S", "60"))
DAEMON_WAIT_INITIAL_DELAY_S = float(
    os.environ.get("REACHY_DAEMON_WAIT_INITIAL_S", "0.5"))
DAEMON_WAIT_MAX_DELAY_S = float(os.environ.get("REACHY_DAEMON_WAIT_MAX_S", "5"))


# SDK home antennas (±10°) — keep in sync with reachy_mini INIT_ANTENNAS.
_INIT_ANTENNAS = (-0.1745, 0.1745)

# Issue #54 — Statue hold timeout. Statue (the boot default) used to hold
# full position-control torque forever with nothing moving, which is where
# the servo hold whine comes from. After this many idle seconds in Statue
# the subconscious rests the motors; a wave / wake / any desire re-energises
# through the normal wake_motors path. <= 0 disables (legacy hold forever).
STATUE_REST_DEFAULT_S = 30.0
# How to rest: ``torque_off`` (default — disable in place, no animation),
# ``sleep_pose`` (goto_sleep then disable, like auto-sleep; head docks so the
# wave camera looks down), ``compliant`` (daemon gravity compensation; needs
# the Placo kinematics engine — falls back to torque_off when refused).
STATUE_REST_MODES = ("torque_off", "sleep_pose", "compliant")


def statue_rest_s() -> float:
    """Idle seconds in Statue before resting the motors. The voice-settable
    user setting (issue #65) wins, then the env knob, then the default."""
    try:
        from ..core import user_settings
        v = user_settings.get("statue_rest_s")
        if v is not None:
            return float(v)
    except Exception:
        pass
    raw = os.environ.get("REACHY_STATUE_REST_S", "").strip()
    if not raw:
        return STATUE_REST_DEFAULT_S
    try:
        return float(raw)
    except ValueError:
        return STATUE_REST_DEFAULT_S


def statue_rest_mode() -> str:
    raw = os.environ.get("REACHY_STATUE_REST_MODE", "").strip().lower()
    return raw if raw in STATUE_REST_MODES else "torque_off"


def _look_ahead_upright(reachy, *, keep_body_yaw: bool = False) -> None:
    """Go to SDK home: head level, looking forward, antennas init, body yaw 0.

    This is the posture leaving Sleep should land in — not the chin-down sleep
    pose, and not the ``wake_up()`` 20° roll emote.

    ``keep_body_yaw`` (issue #54): re-energising from a Statue rest keeps the
    torso where it is (``body_yaw=None``) instead of yanking it to centre.
    """
    from reachy_mini import INIT_HEAD_POSE
    kw = {"head": INIT_HEAD_POSE,
          "body_yaw": None if keep_body_yaw else 0.0, "duration": 2.0}
    if antenna_mod.allow_writes():
        kw["antennas"] = list(_INIT_ANTENNAS)
    try:
        reachy.goto_target(**kw)
    except TypeError:
        if antenna_mod.allow_writes():
            reachy.goto_target(
                INIT_HEAD_POSE, antennas=list(_INIT_ANTENNAS), duration=2.0)
        else:
            reachy.goto_target(INIT_HEAD_POSE, duration=2.0)


def _safe_wake_up(reachy, *, keep_body_yaw: bool = False) -> None:
    """Bring the robot upright looking ahead, surviving a slow daemon.

    Prefer a direct home ``goto_target`` (level head, yaw 0). Fall back to
    ``ReachyMini.wake_up()`` if the SDK import or goto fails. ``wake_up()``
    waits only ``duration + 1.0`` and often raises ``TimeoutError`` under load;
    motors are already enabled, so a timeout must NOT crash the subconscious
    (a crash respawns and re-poses — the "violent" wake).
    """
    try:
        try:
            _look_ahead_upright(reachy, keep_body_yaw=keep_body_yaw)
            return
        except TimeoutError:
            # Issue #54 — the goto WAS sent; the SDK only waited
            # duration + 1 s for the confirm. Falling back to wake_up() here
            # issued a second home goto plus the 20° roll emote (the
            # "violent" double wake at boot) and usually timed out again.
            log.info("look-ahead upright not confirmed in time (daemon busy) "
                     "— move already sent; not falling back to wake_up()")
            return
        except Exception:
            log.debug(
                "look-ahead upright failed; falling back to wake_up()",
                exc_info=True,
            )
        try:
            reachy.wake_up()
        except Exception:
            log.warning(
                "wake_up pose did not confirm in time (daemon slow) — motors "
                "energized, continuing without crashing the subconscious",
                exc_info=True,
            )
    finally:
        try:
            if not antenna_mod.allow_writes():
                antenna_mod.release_antennas(reachy)
        except Exception:
            log.debug("antenna torque off after wake failed (non-fatal)",
                      exc_info=True)


def wait_for_daemon(stop_event: threading.Event) -> bool:
    """Block until the daemon's SDK port accepts a TCP connection (M77).

    Returns True once the port is listening, False if the deadline passed or
    ``stop_event`` was set first — callers then attempt the real ``ReachyMini()``
    connection regardless, so the gate only AVOIDS the cold-boot ECONNREFUSED
    crash, never blocks a genuinely-down daemon forever. Pure-stdlib socket
    probe: no SDK import and NO motor_lock held while we wait, so a slow daemon
    can't block another would-be owner. Shared by the self-owned subconscious
    and the folded app shell (M62), which both open the connection.
    """
    import socket

    deadline = time.monotonic() + DAEMON_WAIT_TIMEOUT_S
    delay = DAEMON_WAIT_INITIAL_DELAY_S
    attempt = 0
    while not stop_event.is_set():
        attempt += 1
        try:
            with socket.create_connection(
                (DAEMON_HOST, DAEMON_PORT), timeout=2.0
            ):
                if attempt > 1:
                    log.info("daemon SDK port %s:%d ready after %d probe(s)",
                             DAEMON_HOST, DAEMON_PORT, attempt)
                return True
        except OSError as e:
            if time.monotonic() >= deadline:
                log.error(
                    "daemon SDK port %s:%d not ready after %.0fs (%d probes)"
                    " — attempting connect anyway: %s",
                    DAEMON_HOST, DAEMON_PORT, DAEMON_WAIT_TIMEOUT_S,
                    attempt, e)
                return False
            log.warning(
                "daemon SDK port %s:%d not ready (probe %d: %s) — retry in "
                "%.1fs", DAEMON_HOST, DAEMON_PORT, attempt, e, delay)
            stop_event.wait(delay)
            delay = min(delay * 1.5, DAEMON_WAIT_MAX_DELAY_S)
    return False


# M77.1 — media-released self-heal. A sibling failure to the M77 cold-boot race,
# found live on 2026-06-05: the guardian (folded app) crash-looped 4,324 times
# over ~11.5h on `ConnectionRefusedError [Errno 111]` and the wake-word never
# armed — the operator just found it "can't wake it". Root cause: the daemon was
# left with media RELEASED (something called release_media() for direct
# camera/OpenCV access and never re-acquired). With media released the local
# camera IPC socket is gone, so `is_local_camera_available()` returns False;
# `ReachyMini(media_backend="default")` on a localhost_only connection then
# auto-selects the WEBRTC backend, which dials a signalling server that isn't
# running -> ConnectionRefused raised INSIDE the ReachyMini() constructor. Because
# it dies AT construction, the app never reaches any code that could re-acquire
# media -> a self-perpetuating deadlock the 10s systemd restart can't escape.
# Manual recovery was a one-liner: `curl -X POST localhost:8000/api/media/acquire`.
# So before we construct ReachyMini, defensively ask the daemon to re-acquire
# media over its plain HTTP API (NO SDK client -- that's the thing that's broken).
# Best-effort: a daemon hiccup here must not block boot, but it MUST run before
# ReachyMini() so the camera socket exists by the time the constructor probes it.
MEDIA_ACQUIRE_TIMEOUT_S = float(
    os.environ.get("REACHY_MEDIA_ACQUIRE_TIMEOUT_S", "3"))


def _daemon_http_url(path: str) -> str:
    # The daemon's HTTP API shares the SDK host:port (8000). Media routes are
    # /api/media/* (parent router prefix /api + media router prefix /media), NOT
    # /api/daemon/media/*.
    return f"http://{DAEMON_HOST}:{DAEMON_PORT}{path}"


# One opener for the daemon media HTTP (issue #116). urlopen-per-call was
# opening a new TCP connection on every Statue frame (~53/min).
_http_opener_obj = None
_media_held = False
_hold_lock = threading.RLock()


def _http_opener():
    """Process-wide urllib opener. Reused for status + acquire."""
    global _http_opener_obj
    with _hold_lock:
        if _http_opener_obj is None:
            import urllib.request
            _http_opener_obj = urllib.request.build_opener()
        return _http_opener_obj


def reset_media_hold() -> None:
    """Forget the local hold so the next :func:`hold_media` POSTs acquire."""
    global _media_held
    with _hold_lock:
        _media_held = False


def media_is_held() -> bool:
    with _hold_lock:
        return _media_held


def hold_media(timeout: float) -> bool:
    """Acquire daemon media once and keep it held.

    Re-acquire only after :func:`reset_media_hold` (get_frame error / release)
    or a failed previous acquire. Never raises. The HTTP POST runs without
    holding ``_hold_lock`` so status readers are not blocked.
    """
    global _media_held
    with _hold_lock:
        if _media_held:
            return True
    if _acquire_media(timeout):
        with _hold_lock:
            _media_held = True
            return True
    return False


def _media_released(timeout: float):
    """GET /api/media/status -> the ``released`` flag.

    Returns True/False when the status is read, or None when it could not be
    read (so the caller acquires defensively rather than guessing). Pure stdlib
    HTTP, no SDK import. Never raises.
    """
    import json
    import urllib.request

    try:
        req = urllib.request.Request(_daemon_http_url("/api/media/status"))
        with _http_opener().open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return bool(body.get("released"))
    except Exception as e:  # noqa: BLE001 — best-effort probe, never fatal
        log.warning("media status probe failed (%s) — will acquire defensively",
                    e)
        return None


def _acquire_media(timeout: float) -> bool:
    """POST /api/media/acquire (idempotent daemon-side). True on a 2xx, False on
    any error. Never raises."""
    import urllib.request

    try:
        req = urllib.request.Request(
            _daemon_http_url("/api/media/acquire"), data=b"", method="POST")
        with _http_opener().open(req, timeout=timeout):
            return True
    except Exception as e:  # noqa: BLE001 — best-effort, never fatal
        log.warning("media acquire POST failed (%s)", e)
        return False


def ensure_media_acquired(timeout: float | None = None) -> None:
    """Self-heal a ``media_released`` daemon before we open ReachyMini (M77.1).

    Best-effort and well-logged: GETs the daemon media status and, if media is
    RELEASED (or the status can't be read), POSTs ``/api/media/acquire`` so the
    local camera socket is back by the time the ``ReachyMini()`` constructor
    probes it — otherwise the constructor falls through to the WEBRTC backend and
    ConnectionRefused-crashes at construction (the 2026-06-05 crash-loop). NEVER
    raises; a transient daemon hiccup here must not block boot. Call AFTER the
    M77 readiness gate (so the daemon HTTP API is listening) and BEFORE
    ReachyMini(). We log a WARNING specifically when media was found released, so
    a recurrence of the deadlock is visible in the journal.
    """
    global _media_held
    timeout = MEDIA_ACQUIRE_TIMEOUT_S if timeout is None else timeout
    released = _media_released(timeout)
    if released is False:
        with _hold_lock:
            _media_held = True
        log.debug("daemon media already acquired; no re-acquire needed")
        return
    if released:
        log.warning(
            "daemon media is RELEASED at startup — re-acquiring before connect "
            "to avoid the WebRTC-fallback ConnectionRefused crash-loop "
            "(see REBOOT_CHECKLIST: media_released)")
    else:
        log.info("daemon media status unreadable — acquiring media defensively")
    if _acquire_media(timeout):
        with _hold_lock:
            _media_held = True
        log.info("daemon media (re)acquired via POST /api/media/acquire")
    else:
        log.warning(
            "media acquire was best-effort and failed — proceeding to connect "
            "anyway (ReachyMini may still fail; systemd will retry)")


class SubconsciousService:
    """One ReachyMini + one queue drain loop + auto-sleep."""

    POLL_INTERVAL_S = 0.1
    # Issue #82 — while motors rest there is nothing to interpolate; tick
    # slower so idle Statue does not spin at 10 Hz. E-stop / energise still
    # interrupt the wait within POLL_INTERVAL_S.
    POLL_RESTING_S = 0.75

    def __init__(
        self,
        queue: DesiresQueue | None = None,
        state_machine: StateMachine | None = None,
        registry=None,
        reachy=None,
        suppress_ambient_fn=None,
        motor_paused_fn=None,
        motor_busy_event=None,
        statue_idle_fn=None,
        estop_latched: bool = False,
        start_resting: bool = False,
        statue_torque_changed=None,
    ) -> None:
        self.queue = queue or DesiresQueue()
        self.state = state_machine or StateMachine(initial=State.IDLE)
        self.registry = registry or default_registry()
        # M86.1 — while guard mode owns the motors (the patrol thread is the
        # sole motor driver), the guardian sets its `_guard_suppress_ambient`
        # flag and injects it here so the subconscious does NOT also drive
        # ambient motion (the M69 antenna-idle) and visually fight a patrol
        # pan. A zero-arg predicate, read each tick. Default => always False,
        # so behaviour is byte-for-byte unchanged outside guard mode.
        self._suppress_ambient_fn = suppress_ambient_fn or (lambda: False)
        # M86.2 — the STRONGER guard gate. M86.1 only stood the antenna-idle
        # down, but the subconscious was still alive and writing motors via
        # other seams (queued MotionDesires, the wake-up/energize on
        # (re)spawn). With the patrol thread ALSO driving the shared handle,
        # two concurrent motor writers raised "Motor communication error!" and
        # killed the subconscious thread (observed live 2026-06-05). When this
        # predicate is True the subconscious performs NO motor WRITES at all —
        # the patrol thread is the genuine sole driver — but TTS still works
        # (announces are spoken via execute_desire(tts_only=True)). Zero-arg,
        # read live each tick; the guardian injects
        # ``lambda: self._guard_motor_paused`` so a subconscious (re)spawned by
        # the M77 supervisor WHILE guard is engaged comes up paused. Default =>
        # always False, so behaviour is byte-for-byte unchanged outside guard.
        self._motor_paused_fn = motor_paused_fn or (lambda: False)
        # Puppet / express Fire while Guard (or look-at) owns the motors:
        # speak now if there is an announce, keep the motion and play it
        # when the pause lifts. Caps so a patrol cannot grow this forever.
        self._held_motion_desires: list = []
        # M24/bug1 — the guard ENTER-race handshake. The guardian owns a
        # threading.Event and injects it here; we SET it around an in-flight
        # non-tts_only execute_desire (i.e. when we ACTUALLY drive motors) and
        # CLEAR it in a finally. The guard patrol thread bound-waits for this to
        # be clear before issuing its first motor command on ENTER, so an
        # already in-flight play_move (which the once-per-desire pause read
        # cannot interrupt) never overlaps the patrol's first pan on the one
        # shared handle. Default => a private Event nobody waits on, so behaviour
        # is byte-for-byte unchanged outside the folded guardian.
        self._motor_busy_event = motor_busy_event or threading.Event()
        # M62 — optional injected ReachyMini. When None (standalone /
        # __main__) run() opens its OWN handle under the file motor_lock
        # exactly as before. When the app shell injects one, we share that
        # single handle (one motor owner, one audio device) and skip both the
        # lock and the open/close — the shell owns the connection lifecycle.
        self._injected_reachy = reachy
        self._stop = threading.Event()
        # M59.4 — e-stop signal. The guardian poll-loop sets this when the
        # WebUI/operator sends the ``kill_motors`` verb; the motor-owning
        # run() loop observes it on its next tick and disables motors with
        # NO goto_sleep animation. Using an Event (not a direct disable call)
        # keeps M1.7 intact: only the thread holding the single ReachyMini
        # ever touches the motors. request_kill_motors() may be called from
        # any thread; the actual disable happens on the owner thread.
        self._kill_motors = threading.Event()
        # Sticky latch: once e-stop fires, refuse enable/wake_up/antenna writes
        # until clear_estop() (guardian wake). The one-shot Event alone is not
        # enough — a concurrent energize/wake_up re-torques antennas after kill
        # (live 2026-07-12: antennas kept shaking after Terminate motors).
        self._estop_latched = False
        # Issue #54 — the guardian's operator e-stop is sticky across
        # respawns: a service spawned while the guardian is e-stopped comes up
        # latched (the start path then torque-offs instead of energising).
        if estop_latched:
            self._estop_latched = True
        # Issue #54 — Statue hold timeout predicate (guardian-injected): True
        # while the robot is genuinely waiting in Statue (IDLE, no chat, no
        # guard / look-at). Default => never, so behaviour is unchanged
        # outside the folded guardian.
        self._statue_idle_fn = statue_idle_fn or (lambda: False)
        self._statue_torque_changed = statue_torque_changed
        # Issue #59 — unlocked Statue/Sleep boot with the daemon's motors
        # already disabled (``--no-wake-up-on-start``): start RESTING — no
        # enable_motors / wake_up. The first wake / wave / desire energises
        # through the normal ``_wake_motors`` path.
        self._start_resting = bool(start_resting)
        # Cross-thread energise request (wave / wake out of a Statue rest).
        self._energize_req = threading.Event()
        # Live mirrors of the run() loop's torque bookkeeping, for the
        # guardian (read-only outside the motor thread).
        self._motors_resting: bool | None = None
        self._watchdog = None
        self.statue_rested = False
        self.rested_on_shutdown = False
        self._compliant = False
        self._reachy = None  # set on start()

    @property
    def motors_resting(self) -> bool | None:
        return self._motors_resting

    @motors_resting.setter
    def motors_resting(self, value: bool | None) -> None:
        previous = self._motors_resting
        self._motors_resting = value
        if self._statue_torque_changed is not None and value is not None and previous is not value:
            try:
                self._statue_torque_changed(value)
            except Exception:
                log.debug("statue torque history unavailable", exc_info=True)
        w = getattr(self, "_watchdog", None)
        if w is not None and value is not None:
            try:
                w.set_motors_resting(bool(value))
            except Exception:
                log.debug("watchdog set_motors_resting failed", exc_info=True)

    def stop(self) -> None:
        self._stop.set()

    def _tick_interval(self) -> float:
        """0.5-1 s while motors rest, 0.1 s otherwise (issue #82)."""
        if self.motors_resting:
            return self.POLL_RESTING_S
        return self.POLL_INTERVAL_S

    @contextlib.contextmanager
    def _routine_motor_slot(self):
        """Claim the service's single writer before checking for a Guardian takeover."""
        self._motor_busy_event.set()
        try:
            yield not (self._motor_paused_fn() or self._estop_latched
                       or self._kill_motors.is_set() or self._stop.is_set())
        finally:
            self._motor_busy_event.clear()

    def _tick_chat_antennas(self, hold, reachy, **state):
        with self._routine_motor_slot() as claimed:
            if not claimed:
                return antenna_mod.NONE
            return antenna_mod.tick_chat_antenna(hold, reachy, **state)

    def _wait_tick(self) -> None:
        """Sleep until the next tick, but wake early on stop / e-stop / energise."""
        interval = self._tick_interval()
        deadline = time.monotonic() + interval
        while not self._stop.is_set():
            if self._kill_motors.is_set() or self._energize_req.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(self.POLL_INTERVAL_S, remaining))

    def request_kill_motors(self) -> None:
        """Signal the motor-owning loop to disable motors immediately.

        Thread-safe; may be called from the guardian poll-loop thread. The
        actual ``disable_motors()`` happens on the run() thread (M1.7 single
        owner). Idempotent — re-arming an already-set event is harmless.
        Latches e-stop so a later desire cannot re-energize until clear_estop().
        """
        log.warning("E-STOP: kill_motors requested — motors will disable "
                    "on next motor-loop tick (no goto_sleep animation)")
        self._estop_latched = True
        self._kill_motors.set()

    def latch_estop(self) -> None:
        """Latch e-stop WITHOUT a kill pulse (respawn under guardian e-stop)."""
        self._estop_latched = True

    def request_energize(self) -> None:
        """Ask the motor-owner loop to re-energise if resting (thread-safe).

        No-op under e-stop or guard motor-pause (``_wake_motors`` enforces).
        """
        self._energize_req.set()

    def clear_estop(self) -> None:
        """Allow motor writes again after an operator e-stop.

        Issue #54: called ONLY by the guardian's explicit ``enable_motors``
        re-enable verb — never by wake / sleep-lock unlock / respawn.
        """
        self._estop_latched = False
        self._kill_motors.clear()
        log.info("E-STOP cleared — motors may re-energize on next desire")

    def _statue_rest(self, reachy, idle_s: float) -> bool:
        """Rest the motors after the Statue hold timeout. True on success."""
        mode = statue_rest_mode()
        log.info("statue rest: idle %.0fs >= %.0fs — resting motors (mode=%s)",
                 idle_s, statue_rest_s(), mode)
        ok = False
        if mode == "compliant":
            try:
                reachy.enable_gravity_compensation()
                self._compliant = True
                ok = True
            except Exception:
                log.info("statue rest: gravity compensation refused — "
                         "falling back to torque_off", exc_info=True)
        if not ok:
            if mode == "sleep_pose":
                try:
                    reachy.goto_sleep()
                except Exception:
                    log.exception("statue rest: goto_sleep failed")
            try:
                reachy.disable_motors()
                ok = True
            except Exception:
                log.exception("statue rest: disable_motors failed")
        if ok:
            self.statue_rested = True
            try:
                motor_state.write_motors_resting()
            except Exception:
                log.debug("statue rest write_motors_resting failed",
                          exc_info=True)
        return ok

    def _do_disable_motors(self, reachy) -> bool:
        """Best-effort torque-off. Retries; also targets antennas by name.

        Returns True if at least one disable call appeared to succeed.
        """
        ok = False
        # Cancel any interpolating goto (wake_up / pan) that would re-command
        # joints after torque-off.
        try:
            cancel = getattr(reachy, "cancel_move", None)
            if callable(cancel):
                cancel()
        except Exception:
            log.debug("e-stop cancel_move failed (non-fatal)", exc_info=True)
        for attempt in range(3):
            try:
                reachy.disable_motors()
                ok = True
                break
            except Exception:
                log.warning(
                    "e-stop disable_motors attempt %d/3 failed",
                    attempt + 1, exc_info=True,
                )
                self._stop.wait(0.15)
        # Explicit antenna IDs — vibration often lives in XL330 antennas even
        # when a full disable partially fails.
        try:
            reachy.disable_motors(ids=["left_antenna", "right_antenna"])
            ok = True
        except Exception:
            log.debug("e-stop antenna-only disable failed (non-fatal)",
                      exc_info=True)
        return ok

    def _wait_for_daemon(self) -> bool:
        """Gate on daemon readiness, responsive to our stop() (M77).

        Thin wrapper over the module-level :func:`wait_for_daemon` so the same
        probe-with-backoff is shared with the folded app shell.
        """
        return wait_for_daemon(self._stop)

    def run(self) -> int:
        # M51 — one-shot copy of /tmp/reachy-* legacy state into the new
        # XDG dir. Runs BEFORE any module reads its persistent-state path
        # (notifications.py, auto_quiet.py, tts/engines.py, etc.) so a Pi
        # reboot pre-cutover doesn't lose history. Idempotent.
        try:
            n = _m51_auto_migrate()
            if n:
                log.info("M51: auto-migrated %d state file(s) from /tmp", n)
        except Exception:
            log.exception("M51 auto-migrate raised (non-fatal)")

        log.info("subconscious starting (T_idle=%.0fs)", T_IDLE_MOTOR_SLEEP_S)
        try:
            # M62 — connection ownership. Two modes, one loop body:
            #  * injected (app shell already opened the single ReachyMini and is
            #    the sole motor owner): share that handle, take NO file
            #    motor_lock and do NOT open/close — the shell owns its lifecycle.
            #  * self-owned (standalone / __main__): open our own handle under
            #    the file motor_lock exactly as before, gated on M77 readiness.
            # nullcontext lets both paths flow through the same `with` below so
            # the drain loop is identical regardless of who owns the connection.
            if self._injected_reachy is not None:
                log.info(
                    "subconscious using injected ReachyMini (shared-owner mode)"
                )
                lock_cm: contextlib.AbstractContextManager = contextlib.nullcontext()
                reachy_cm: contextlib.AbstractContextManager = contextlib.nullcontext(
                    self._injected_reachy
                )
            else:
                from reachy_mini import ReachyMini

                # M77: gate on daemon readiness so a cold-boot race (SDK port not
                # yet listening) doesn't crash us with an unrecoverable
                # ECONNREFUSED. Best-effort: on timeout we still attempt connect.
                self._wait_for_daemon()
                # M1.7: motor mutex. Refuse to start if another owner is alive.
                lock_cm = motor_lock(name="subconscious-body")
                from ..core import sdk_ws_options  # #211, flag default off
                sdk_ws_options.install_from_env()
                reachy_cm = ReachyMini()
            with lock_cm, reachy_cm as reachy:
                self._reachy = reachy
                try:
                    antenna_mod.gate_reachy(reachy)
                except Exception:
                    log.debug("antenna gate_reachy failed (non-fatal)", exc_info=True)
                # M86.2 — if we are (re)spawned WHILE guard mode owns the
                # motors (the M77 supervisor respawned us mid-patrol, observed
                # live), come up MOTOR-PAUSED: do NOT energize + play the
                # wake-up motion here — that is a motor WRITE that fights the
                # patrol thread (it raised "Motor communication error!" and
                # killed this thread). The patrol thread is the sole driver; it
                # already energised the motors on guard enter. Read live so a
                # guard EXIT later lets the normal wake-on-desire path re-energise.
                if self._estop_latched or self._kill_motors.is_set():
                    log.warning(
                        "subconscious starting under E-STOP — skip energize/"
                        "wake_up; torque off if possible"
                    )
                    self._estop_latched = True
                    try:
                        self.queue.clear()
                    except Exception:
                        log.exception("e-stop queue clear at start failed")
                    try:
                        self._do_disable_motors(reachy)
                    except Exception:
                        log.exception("e-stop disable at start failed")
                    motors_at_rest_init = True
                    try:
                        motor_state.write_motors_resting()
                    except Exception:
                        pass
                    self._kill_motors.clear()
                elif self._motor_paused_fn():
                    log.info(
                        "subconscious starting MOTOR-PAUSED (guard mode owns "
                        "motors) — skipping energize + wake_up; patrol is the "
                        "sole motor driver"
                    )
                    # Treat as at-rest so the FIRST non-paused desire (after
                    # guard exit) fires wake_motors_fn and re-energises us.
                    motors_at_rest_init = True
                elif self._start_resting:
                    log.info(
                        "subconscious starting RESTING (boot: daemon motors "
                        "disabled) — no enable/wake_up; a wake word, wave or "
                        "desire energises"
                    )
                    self._start_resting = False   # one-shot (boot only)
                    motors_at_rest_init = True
                    self.motors_resting = True
                    self.statue_rested = True
                    try:
                        motor_state.write_motors_resting()
                    except Exception:
                        log.debug("write_motors_resting failed", exc_info=True)
                elif START_ASLEEP:
                    # M12: stay quiet on boot; first desire wakes us up.
                    log.info(
                        "subconscious starting in start-asleep mode "
                        "(REACHY_START_ASLEEP=1); motors at rest"
                    )
                    try:
                        reachy.goto_sleep()
                        reachy.disable_motors()
                    except Exception:
                        log.exception(
                            "start-asleep init failed; falling back to awake"
                        )
                        if not (self._estop_latched or self._kill_motors.is_set()):
                            reachy.enable_motors()
                            _safe_wake_up(reachy)
                    motors_at_rest_init = True
                else:
                    # Energize can take many seconds (wake_up). An e-stop that
                    # lands mid-wake_up must still win: re-check and torque-off
                    # after (live: kill → wake_up still drove antennas).
                    if self._estop_latched or self._kill_motors.is_set():
                        log.warning(
                            "E-STOP before energize — skip enable/wake_up")
                        try:
                            self.queue.clear()
                            self._do_disable_motors(reachy)
                        except Exception:
                            log.exception("e-stop pre-energize disable failed")
                        self._estop_latched = True
                        self._kill_motors.clear()
                        motors_at_rest_init = True
                    else:
                        reachy.enable_motors()
                        _safe_wake_up(reachy)
                        if self._estop_latched or self._kill_motors.is_set():
                            log.warning(
                                "E-STOP during wake_up — torque off immediately "
                                "(cancel antenna init pose)"
                            )
                            try:
                                self.queue.clear()
                                self._do_disable_motors(reachy)
                            except Exception:
                                log.exception(
                                    "e-stop post-wake_up disable failed")
                            self._estop_latched = True
                            self._kill_motors.clear()
                            motors_at_rest_init = True
                        else:
                            log.info(
                                "subconscious connected + motors energized")
                            motors_at_rest_init = False
                            # Issue #54 — publish energised (the boot / conv
                            # awake waits key on this; nothing wrote it before
                            # the first primitive).
                            try:
                                motor_state.write_motor_wake()
                            except Exception:
                                log.debug("write_motor_wake failed", exc_info=True)

                # M1.8: read-only watchdog observing motor positions. Wrapped
                # because Thread.start() can raise RuntimeError("can't start new
                # thread") under thread exhaustion (observed on this Pi) — and
                # this runs BEFORE the loop's try/finally + disengage, so an
                # unguarded raise here would skip cleanup and leave the motors
                # ENERGISED (esp. on the folded/injected path where the reachy
                # context-exit is a no-op). Degrade to no watchdog instead.
                watchdog = None
                try:
                    watchdog = MotorWatchdog(reachy)
                    self._watchdog = watchdog
                    reachy._subconscious_watchdog = watchdog  # type: ignore[attr-defined]
                    watchdog.set_motors_resting(bool(self.motors_resting))
                    watchdog.start()
                except Exception:
                    log.exception("motor watchdog failed to start (non-fatal; "
                                  "continuing without it)")
                    watchdog = None

                # M50.2 — noise-aware auto-quiet controller. Daemon
                # thread, 30 s poll, reads M50.1's ambient-noise file
                # and auto-activates quiet mode on sustained loudness.
                # All failures are swallowed inside the thread — never
                # blocks the motor loop. Disabled by env REACHY_AUTO_QUIET_ON_NOISE=0.
                try:
                    auto_quiet_ctrl = spawn_default_controller()
                except Exception:
                    log.exception(
                        "auto_quiet controller failed to start (non-fatal)"
                    )
                    auto_quiet_ctrl = None

                # M58 — night-time volume scheduler. Daemon thread, 60 s
                # poll; dims PCM to the configured night level inside the
                # configured window and restores the stored day level after.
                # File-backed config so the WebUI edits apply live. Failures
                # swallowed — never blocks the motor loop.
                try:
                    from ..audio.night_volume import spawn_default_scheduler
                    night_volume_sched = spawn_default_scheduler()
                except Exception:
                    log.exception(
                        "night-volume scheduler failed to start (non-fatal)")
                    night_volume_sched = None

                # M70 — power-state controller. Writes the file-backed power
                # contract (source + feature profile) that this loop and other
                # processes read to gate "superior" features. Daemon thread;
                # all failures swallowed so it never blocks the motor loop.
                try:
                    power_ctrl = power_mod.PowerController()
                    power_ctrl.start()
                except Exception:
                    log.exception("power controller failed to start (non-fatal)")
                    power_ctrl = None

                # M20.14 — generic MQTT event-bus subscriber. Daemon thread,
                # only started when REACHY_MQTT_SUB_TOPICS is configured;
                # otherwise spawn_default_subscriber() returns None and
                # default behaviour is unchanged. Best-effort: a broker that
                # is down at startup is retried on a slow cadence inside the
                # thread, and every adapter/enqueue failure is swallowed —
                # never blocks the motor loop. Turns configured MQTT topics
                # into NotificationRequests enqueued via the standard path.
                try:
                    mqtt_sub = spawn_default_subscriber()
                except Exception:
                    log.exception("mqtt subscriber failed to start (non-fatal)")
                    mqtt_sub = None

                # M78 — transcript-driven ambient expression. Only when a real
                # LLM backend is configured (EXPRESS_LLM_MODE=instructor|hf);
                # with the noop default this stays None so bench/standalone is
                # unaffected and incurs no HF cost. The chooser runs on its own
                # daemon thread, but the MotionDesires it enqueues are animated
                # by THIS motor-owner loop — it never touches motors directly.
                # Engagement is the M62 conversation heartbeat (the folded state
                # machine never enters SPEAKING/THINKING), and cadence is
                # content-driven: one expression per EXPRESS_WORD_THRESHOLD words
                # of new transcript. All failures swallowed — never blocks the loop.
                expression_llm = None
                try:
                    express_backend = make_default_llm()
                    if express_backend is not noop_llm:
                        expression_llm = ExpressionLLM(
                            state=self.state,
                            queue=self.queue,
                            llm=express_backend,
                            t_throttle_s=EXPRESS_MIN_THROTTLE_S,
                            engaged_fn=lambda: (
                                conversation_activity_age_s() < CONV_NAP_GRACE_S
                            ),
                            anim_gate_fn=_anim_gate_open,
                            word_threshold=EXPRESS_WORD_THRESHOLD,
                        )
                        expression_llm.start()
                        log.info(
                            "M78 expression-llm enabled "
                            "(word_threshold=%d, throttle=%.1fs)",
                            EXPRESS_WORD_THRESHOLD, EXPRESS_MIN_THROTTLE_S,
                        )
                    else:
                        log.info(
                            "M78 expression-llm disabled "
                            "(EXPRESS_LLM_MODE unset/noop)"
                        )
                except Exception:
                    log.exception("expression-llm failed to start (non-fatal)")
                    expression_llm = None

                # M69 — antenna-listening idle animation. Pure controller; the
                # pose is only ever applied below on THIS (motor-owner) thread.
                antenna_listener = antenna_mod.AntennaListener()
                antenna_last_ts = 0.0
                antenna_interval = ANTENNA_UPDATE_S
                antenna_chat = antenna_mod.ChatAntennaHold()

                # M87 — time-based micro-expression layer. Keeps the robot
                # subtly alive (a small "I'm-listening" tic on a fixed minimum
                # interval) while a conversation is live but quiet — distinct
                # from M78's content-driven, LLM-backed ambient expressions.
                # Pure + fully injected; it NEVER touches motors, only ENQUEUEs
                # a small ambient MotionDesire that THIS loop drains and plays
                # (M1.7 single owner). Engagement is the same M62 conversation
                # heartbeat M78 uses; it stands down under the M86.1 guard
                # suppression; and queue_idle_fn keeps it gap-filling only
                # (fires only when nothing is queued or playing), so it never
                # piles on top of a real gesture. With no live conversation it
                # is a no-op, so default/idle/asleep behaviour is unchanged.
                def _robot_speaking() -> bool:
                    try:
                        from ..core.live_contracts import read_guardian_state
                        snap = read_guardian_state() or {}
                        return str(snap.get("state") or "").upper() == "SPEAKING"
                    except Exception:
                        return False

                micro_expr = MicroExpressionEmitter(
                    enqueue=self.queue.enqueue,
                    now=time.monotonic,
                    engaged_fn=lambda: (
                        conversation_activity_age_s() < CONV_NAP_GRACE_S
                        and _anim_gate_open()
                    ),
                    # M86.1 suppress OR M86.2 motor-pause — either stands the
                    # micro-expression down so it never enqueues a desire that
                    # would move motors while the patrol thread owns them.
                    suppressed_fn=lambda: (
                        self._suppress_ambient_fn() or self._motor_paused_fn()
                    ),
                    # Idle == nothing queued AND nothing playing. This branch
                    # (the else below) only runs on a tick that drained no
                    # desire, so the executor isn't mid-gesture; a zero queue
                    # depth additionally rules out a desire another process
                    # appended this tick that we'd otherwise stack on top of.
                    queue_idle_fn=lambda: self.queue.depth() == 0,
                    # Issue #77: no micro-nod while TTS is in flight.
                    speaking_fn=_robot_speaking,
                )

                # M6.5 auto-sleep state. With M12 START_ASLEEP (or M86.2
                # motor-paused on a guard-mode respawn) we begin in the at-rest
                # state so the executor's wake_motors_fn fires on the first
                # (non-paused) desire instead of after T_IDLE_MOTOR_SLEEP_S.
                last_activity_ts = time.monotonic()
                motors_at_rest = motors_at_rest_init

                try:
                    # Wake callable: idempotent. The executor decides WHEN to
                    # invoke it so synth can headstart while motors stay at rest.
                    def _wake_motors() -> None:
                        nonlocal motors_at_rest
                        # M86.2 — never energize while the patrol thread owns
                        # the motors. enable_motors()+wake_up() is a motor WRITE;
                        # firing it concurrently with a patrol pan is exactly the
                        # conflict that raised "Motor communication error!" and
                        # killed this thread live. The executor is called with
                        # tts_only=True while paused so it never even reaches
                        # here, but guard belt-and-braces in case another caller
                        # invokes it.
                        if self._estop_latched or self._kill_motors.is_set():
                            log.warning("wake_motors suppressed (e-stop latched)")
                            return
                        if self._motor_paused_fn():
                            log.debug("wake_motors suppressed (guard motor-pause)")
                            return
                        if not motors_at_rest:
                            return
                        from_statue = self.statue_rested
                        log.info("waking motors for new desire(s)%s",
                                 " (from Statue rest)" if from_statue else "")
                        try:
                            if self._compliant:
                                try:
                                    reachy.disable_gravity_compensation()
                                except Exception:
                                    log.debug("disable_gravity_compensation "
                                              "failed", exc_info=True)
                                self._compliant = False
                            reachy.enable_motors()
                            # Statue rest is torque-off IN PLACE: keep the
                            # torso where it is (no centre yank).
                            _safe_wake_up(reachy, keep_body_yaw=from_statue)
                            motors_at_rest = False
                            self.motors_resting = False
                            self.statue_rested = False
                            try:
                                motor_state.write_motor_wake()
                            except Exception:
                                log.debug("write_motor_wake failed",
                                          exc_info=True)
                        except Exception:
                            log.exception("wake_up on activity failed")
                            # Torque may be partly on while we still say
                            # "at rest" — make the bookkeeping true again.
                            try:
                                reachy.disable_motors()
                            except Exception:
                                log.debug("disable after failed wake failed",
                                          exc_info=True)

                    while not self._stop.is_set():
                        # M59.4 — e-stop: kill motors NOW, no animation.
                        # Checked FIRST so a pending kill pre-empts the whole
                        # tick (drain, execute, auto-sleep). This is the SINGLE
                        # motor owner (M1.7), so disabling here is the only
                        # safe place to do it. Contrast the `sleep` verb which
                        # animates via goto_sleep before disabling.
                        # M86.2 NOTE: deliberately NOT gated on motor_paused —
                        # an operator e-stop is a SAFETY override that must
                        # always disable the motors, even mid-guard. The patrol
                        # thread's own goto_target calls are try/except-wrapped,
                        # so a concurrent disable just makes its next move a
                        # harmless no-op.
                        if self._kill_motors.is_set() or self._estop_latched:
                            if self._kill_motors.is_set() or not motors_at_rest:
                                log.warning(
                                    "E-STOP executing on motor-owner thread: "
                                    "clearing queue + disable_motors() "
                                    "(NO goto_sleep)"
                                )
                                try:
                                    self.queue.clear()
                                except Exception:
                                    log.exception("e-stop queue clear failed")
                                if not self._do_disable_motors(reachy):
                                    log.error(
                                        "e-stop: all disable_motors attempts "
                                        "failed — antennas may still hold torque"
                                    )
                                motors_at_rest = True
                                try:
                                    motor_state.write_motors_resting()
                                except Exception:
                                    log.debug(
                                        "motor_state write_motors_resting failed",
                                        exc_info=True,
                                    )
                                self._estop_latched = True
                                self._kill_motors.clear()
                            # Stay latched: do not process desires/antenna until
                            # clear_estop() (operator enable_motors verb).
                            self.motors_resting = motors_at_rest
                            self._energize_req.clear()
                            self._wait_tick()
                            continue

                        # Issue #54 — cross-thread energise (a wave / wake
                        # out of a Statue rest needs torque BEFORE the
                        # guardian's own torso-orient write).
                        if self._energize_req.is_set():
                            self._energize_req.clear()
                            if motors_at_rest:
                                with self._routine_motor_slot() as claimed:
                                    if claimed:
                                        _wake_motors()
                                last_activity_ts = time.monotonic()
                        self.motors_resting = motors_at_rest

                        # M20.6 — last-mile notification → desire drain.
                        # Runs BEFORE the desires drain so any pending HA/MQTT
                        # notification becomes a desire and gets executed in
                        # the same tick. Failures are swallowed: a broken
                        # classifier or unreachable notification queue must
                        # never crash the subconscious motor loop.
                        try:
                            drain_notifications_to_desires(
                                desires_queue=self.queue,
                            )
                        except Exception:
                            log.exception(
                                "notification drainer raised; continuing tick"
                            )

                        # M86.2 — read the guard motor-pause each tick. While True
                        # the patrol thread is the sole motor driver, so we stand
                        # down: TTS-only desires (announces still speak; no
                        # primitive/antenna/wake-up motor write), no antenna twitch,
                        # no auto-sleep. This per-tick read drives the else-branch
                        # gates below; a per-DESIRE re-read inside the loop drives
                        # the (seconds-long, blocking) executor.
                        motor_paused = self._motor_paused_fn()

                        if (
                            not motors_at_rest
                            and not self._estop_latched
                            and not motor_paused
                        ):
                            try:
                                from ..expression import think_cue as _think_cue
                                # Advance the head-cue state machine only
                                # (expire / one drift enqueue). The 10 Hz
                                # ponder is gone and was never the live
                                # jitter — that was mid-chat release_antennas.
                                _think_cue.maybe_advance()
                            except Exception:
                                log.debug("think-cue advance failed",
                                          exc_info=True)

                        desires = list(self.queue.drain() or [])
                        # Play puppet/express moves that arrived while Guard
                        # (or look-at) owned the motors, in the order they
                        # were Fired, before anything new this tick.
                        if not self._motor_paused_fn() and self._held_motion_desires:
                            desires = list(self._held_motion_desires) + desires
                            self._held_motion_desires = []
                        if desires:
                            for i, d in enumerate(desires):
                                if self._stop.is_set():
                                    break
                                # M24/bug2 — RE-READ the pause flag per desire, not
                                # just once per batch. A drained batch can hold the
                                # motors for tens of seconds (each play_move blocks
                                # ~2-6s); reading once let a guard ENTER landing
                                # mid-batch keep driving motors for every remaining
                                # desire — colliding with the patrol. Per-desire, the
                                # takeover lands on the very next desire.
                                desire_motor_paused = self._motor_paused_fn()
                                # Remaining queue depth = items still after this one.
                                remaining = len(desires) - i - 1
                                # Guard / look-at owns motors: speak now, keep
                                # the move for when Puppet/Active gets the body.
                                if desire_motor_paused and desire_has_held_motion(d):
                                    try:
                                        execute_desire(
                                            d, reachy, self.registry,
                                            wake_motors_fn=_wake_motors,
                                            motors_at_rest=motors_at_rest,
                                            queue_depth=remaining,
                                            tts_only=True,
                                        )
                                    except Exception:
                                        log.exception("execute_desire (held) raised; continuing")
                                    if len(self._held_motion_desires) >= _HELD_MOTION_CAP:
                                        self._held_motion_desires.pop(0)
                                    self._held_motion_desires.append(motion_only_copy(d))
                                    log.info(
                                        "held motion desire %s until motors free (held=%d)",
                                        getattr(d, "id", "?"),
                                        len(self._held_motion_desires),
                                    )
                                    continue
                                # M24/bug1 (+ Wave-2 TOCTOU hardening) — when this
                                # desire ACTUALLY drives motors (NOT tts_only),
                                # flag the guardian's motor-busy Event for the whole
                                # (blocking ~2-6s) execute_desire so the guard
                                # patrol's ENTER barrier waits for us before its
                                # first motor command. Cleared in finally even on
                                # raise. tts_only desires touch no motors.
                                #
                                # Close the read->set TOCTOU: a guard ENTER landing
                                # between the pause read above and the Event set
                                # could let the patrol's barrier observe the Event
                                # still clear and issue its first motor command
                                # while we commit to a real (stale tts_only=False)
                                # write -> two writers. So AFTER setting the Event
                                # we RE-READ the pause flag; if guard engaged in
                                # that gap we DOWNGRADE this desire to tts_only and
                                # drive no motors the patrol didn't see us claim.
                                # (If the re-read is still False, guard hadn't
                                # engaged yet, so any patrol that later spawns sees
                                # the Event already SET and waits — race closed.)
                                motor_writing = not desire_motor_paused
                                if motor_writing:
                                    self._motor_busy_event.set()
                                    if self._motor_paused_fn():
                                        # guard engaged in the read->set gap
                                        desire_motor_paused = True
                                        motor_writing = False
                                        self._motor_busy_event.clear()
                                handoff_owner = None
                                if (motor_writing
                                        and getattr(d, "source", None) == "ambient"):
                                    if not _anim_gate_open():
                                        log.info(
                                            "anim-handoff: drop stale ambient "
                                            "desire (gate closed)")
                                        if motor_writing:
                                            self._motor_busy_event.clear()
                                        continue
                                    handoff_owner = _begin_anim_handoff(d)
                                try:
                                    execute_desire(
                                        d, reachy, self.registry,
                                        wake_motors_fn=_wake_motors,
                                        motors_at_rest=motors_at_rest,
                                        queue_depth=remaining,
                                        tts_only=desire_motor_paused,
                                    )
                                except Exception:
                                    log.exception("execute_desire raised; continuing")
                                finally:
                                    abort = None
                                    if self._estop_latched or self._kill_motors.is_set():
                                        abort = "estop"
                                    _end_anim_handoff(handoff_owner, abort=abort)
                                    if motor_writing:
                                        self._motor_busy_event.clear()
                            last_activity_ts = time.monotonic()
                            # Motor-whine fix: micro-expressions wait a full
                            # quiet interval AFTER any motion, not after the
                            # previous fire (clips were nearly back-to-back).
                            if micro_expr is not None:
                                micro_expr.note_activity(last_activity_ts)
                            # M69 — activity (a wake greeting, a response, etc.)
                            # is the "event" that re-anchors the listening
                            # antenna: forget the current choice so the next
                            # idle stretch re-randomises which ear leans in.
                            antenna_listener.reset()
                            # Live jitter: do NOT arm release_antennas after
                            # every desire. A micro_head + anim-handoff restore
                            # was clearing this flag and torque-off'ing the
                            # XL330s ~0.15 s later (~25–26 s cadence).
                            chat_on = (
                                conversation_activity_age_s()
                                < CONV_NAP_GRACE_S
                            )
                            antennas_moved = False
                            try:
                                from ..motion.scale import desire_commands_antennas
                                antennas_moved = desire_commands_antennas(d)
                            except Exception:
                                antennas_moved = False
                            antenna_chat.note_motion_done(
                                conversation_active=chat_on,
                                antennas_moved=antennas_moved,
                            )
                            if chat_on and antennas_moved:
                                # Clip moved antennas: one restore to the
                                # fixed hold pose. Not a periodic poke.
                                action = self._tick_chat_antennas(
                                    antenna_chat, reachy,
                                    conversation_active=True,
                                    motors_at_rest=(
                                        motors_at_rest
                                        or self._estop_latched
                                    ),
                                    motor_paused=motor_paused,
                                )
                                if action == antenna_mod.HOLD:
                                    self._antenna_rested = False
                            if not chat_on:
                                self._antenna_rested = False
                        else:
                            # M69 — antenna-listening idle animation. Only while
                            # motors are awake, the toggle is on (default), and
                            # the active power profile allows it (AC; off on
                            # battery to save energy). Throttled to antenna_interval
                            # (5 s moving / 20 s inside the pose deadband).
                            now_mono = time.monotonic()
                            if (
                                not motors_at_rest
                                and not self._estop_latched
                                and (now_mono - antenna_last_ts) >= antenna_interval
                                and antenna_mod.enabled()
                                and power_mod.profile_from_contract().antenna_listening
                                # M86.1/M86.2 — stand down while the guard patrol
                                # owns the motors, so an antenna twitch (a motor
                                # WRITE via set_target) can't overlap a sweep pan.
                                # Either gate stands it down (motor_paused is the
                                # stronger M86.2 flag; suppress_ambient the M86.1).
                                and not self._suppress_ambient_fn()
                                and not motor_paused
                                # Stand down during (and for CONV_NAP_GRACE_S
                                # after) a conversation: while engaged the
                                # micro-expression layer owns the idle gaps, and
                                # an antenna tracking the room's own speech noise
                                # would just fidget at the user. Same engaged
                                # predicate the micro-expr + auto-sleep use.
                                and conversation_activity_age_s() >= CONV_NAP_GRACE_S
                            ):
                                antenna_last_ts = now_mono
                                antenna_pose = antenna_listener.pose_for_current_noise()
                                current_ant = None
                                try:
                                    got = reachy.get_current_joint_positions()
                                    if (isinstance(got, (tuple, list)) and len(got) >= 2
                                            and isinstance(got[1], (tuple, list))
                                            and len(got[1]) >= 2):
                                        current_ant = [float(got[1][0]), float(got[1][1])]
                                except Exception:
                                    current_ant = None
                                last_sent = getattr(antenna_listener, "last_sent_pose", None)
                                if not isinstance(last_sent, (list, tuple)):
                                    last_sent = None
                                near = (
                                    antenna_pose is None
                                    or not antenna_mod.should_command_pose(
                                        antenna_pose,
                                        current=current_ant,
                                        last_sent=last_sent,
                                    )
                                )
                                if not near:
                                    try:
                                        with self._routine_motor_slot() as claimed:
                                            if claimed:
                                                reachy.set_target(antennas=antenna_pose)
                                                mark = getattr(antenna_listener, "mark_sent", None)
                                                if callable(mark):
                                                    mark(antenna_pose)
                                    except Exception:
                                        log.debug(
                                            "antenna-listening set_target failed",
                                            exc_info=True,
                                        )
                                        near = True
                                antenna_interval = antenna_mod.poll_interval_s(
                                    near_target=near)
                                self._antenna_rested = False
                            else:
                                # Chat: one set_target of the fixed pose.
                                # The servo holds it. No per-tick re-writes.
                                # Release once when the chat ends or on sleep.
                                action = self._tick_chat_antennas(
                                    antenna_chat, reachy,
                                    conversation_active=(
                                        conversation_activity_age_s()
                                        < CONV_NAP_GRACE_S
                                    ),
                                    motors_at_rest=(
                                        motors_at_rest or self._estop_latched
                                    ),
                                    motor_paused=motor_paused,
                                )
                                if action == antenna_mod.RELEASE:
                                    self._antenna_rested = True
                                elif action == antenna_mod.HOLD:
                                    self._antenna_rested = False
                            # M87 — time-based micro-expression. Only while
                            # motors are awake (off when asleep); the emitter
                            # itself enforces the conversation gate, the M86.1
                            # guard suppression, queue-idle gap-filling, and the
                            # min-interval throttle, then ENQUEUEs at most one
                            # small ambient desire for this same loop to play.
                            # Never raises. We're in the else branch (nothing
                            # was drained this tick), so the executor isn't
                            # mid-gesture when this runs.
                            if not motors_at_rest:
                                micro_expr.step()
                            # Auto-sleep is operator-configurable + OFF by
                            # default (the robot stays energized on idle).
                            # Read the live config each idle tick so a dashboard
                            # toggle / timeout change applies without a restart.
                            autosleep_on, autosleep_idle = autosleep_mod.config()
                            idle = time.monotonic() - last_activity_ts
                            if (
                                not motors_at_rest
                                and idle > autosleep_idle
                                and (
                                    conversation_activity_age_s() < CONV_NAP_GRACE_S
                                    # M86.2 — never auto-sleep while guard owns
                                    # the motors: goto_sleep()/disable_motors()
                                    # are motor WRITES that would fight a patrol
                                    # pan. Defer (re-anchor) so the idle clock
                                    # starts fresh from the lull once guard exits.
                                    or motor_paused
                                )
                            ):
                                # M62 — never auto-sleep mid-conversation. A live
                                # chat keeps a freshness heartbeat (the conv
                                # bridge stamps user-speech VAD edges + robot
                                # gestures). While it's fresh, treat the chat as
                                # activity and defer the nap; re-anchor so the
                                # nap later counts from the lull, not from the
                                # last gesture. Only a lapsed conversation — or a
                                # notification-only idle, which never stamps —
                                # falls through to the nap below. (M86.2 also
                                # defers here while guard motor-paused.)
                                last_activity_ts = time.monotonic()
                            elif autosleep_on and not motors_at_rest and idle > autosleep_idle:
                                log.info(
                                    "auto-sleep: idle %.0fs >= %.0fs — disengaging motors",
                                    idle, autosleep_idle,
                                )
                                # Brief functional announce so an operator can
                                # tell if the idle timer is false-firing.
                                # Set NAP_ANNOUNCE=0 to silence.
                                if os.environ.get("NAP_ANNOUNCE", "1") == "1":
                                    try:
                                        from ..tts import speak
                                        # M62: speak the nap announce in the
                                        # active persona's own voice (not the
                                        # generic default), so the same
                                        # character that greeted on wake is the
                                        # one that says goodnight. Best-effort:
                                        # an unreadable persona just falls back
                                        # to piper's default voice.
                                        try:
                                            from ..identity.personas import current_persona
                                            nap_voice = current_persona().voice
                                        except Exception:
                                            nap_voice = None
                                        speak("Going to rest.", voice=nap_voice)
                                    except Exception:
                                        log.exception("nap-announce failed (non-fatal)")
                                with self._routine_motor_slot() as claimed:
                                    if claimed:
                                        try:
                                            reachy.goto_sleep()
                                        except Exception:
                                            log.exception("goto_sleep (idle) failed")
                                        try:
                                            reachy.disable_motors()
                                        except Exception:
                                            log.exception("disable_motors (idle) failed")
                                        motors_at_rest = True
                                        # Surface auto-sleep to the UI (M36).
                                        try:
                                            motor_state.write_motors_resting()
                                        except Exception:
                                            log.debug(
                                                "motor_state write_motors_resting failed",
                                                exc_info=True,
                                            )
                            # Issue #54 — Statue hold timeout: rest the motors
                            # after statue_rest_s() idle seconds waiting in
                            # Statue (no motion = no reason to hold torque).
                            rest_after = statue_rest_s()
                            if (
                                not motors_at_rest
                                and rest_after > 0
                                and not motor_paused
                                and idle > rest_after
                                and conversation_activity_age_s() >= CONV_NAP_GRACE_S
                                and self._statue_idle_fn()
                            ):
                                with self._routine_motor_slot() as claimed:
                                    if claimed and self._statue_rest(reachy, idle):
                                        motors_at_rest = True
                                        self.motors_resting = True
                        self._wait_tick()
                finally:
                    if watchdog is not None:
                        log.info(
                            "watchdog snapshot at shutdown: %s; "
                            "motors_at_rest=%s",
                            watchdog.snapshot(), motors_at_rest,
                        )
                        watchdog.stop()
                    if expression_llm is not None:
                        try:
                            expression_llm.stop()
                        except Exception:
                            log.exception("expression-llm stop failed (non-fatal)")
                    if auto_quiet_ctrl is not None:
                        try:
                            auto_quiet_ctrl.stop()
                        except Exception:
                            log.exception("auto_quiet stop failed (non-fatal)")
                    if power_ctrl is not None:
                        try:
                            power_ctrl.stop()
                        except Exception:
                            log.exception("power controller stop failed (non-fatal)")
                    if mqtt_sub is not None:
                        try:
                            mqtt_sub.stop()
                        except Exception:
                            log.exception("mqtt subscriber stop failed (non-fatal)")
                    if night_volume_sched is not None:
                        try:
                            night_volume_sched.stop()
                        except Exception:
                            log.exception(
                                "night-volume scheduler stop failed (non-fatal)")

                # Final shutdown: if already at rest, no-op; else disengage.
                # M86.2 — but NEVER disengage while still motor-paused: the
                # patrol thread owns the motors, and goto_sleep/disable here
                # would fight it. In the normal teardown sequence guard EXIT
                # already ran (sleep() exits guard before stopping us), so this
                # predicate is False and we disengage as usual; this guard only
                # covers a stop that somehow races an still-engaged guard.
                paused_now = self._motor_paused_fn()
                log.info("subconscious shutting down (motors_at_rest=%s paused=%s)",
                         motors_at_rest, paused_now)
                if not motors_at_rest and not paused_now:
                    try:
                        reachy.goto_sleep()
                    except Exception:
                        log.exception("goto_sleep failed during shutdown")
                    try:
                        reachy.disable_motors()
                        motors_at_rest = True
                    except Exception:
                        log.exception("disable_motors failed during shutdown")
                if motors_at_rest:
                    # Issue #54 — publish rest (Sleep used to leave the file
                    # saying energised until a kill_motors) and tell the
                    # guardian the teardown really torque-offed.
                    self.rested_on_shutdown = True
                    self.motors_resting = True
                    try:
                        motor_state.write_motors_resting()
                    except Exception:
                        log.debug("shutdown write_motors_resting failed",
                                  exc_info=True)

        except MotorLockHeld as e:
            log.error("subconscious refusing to start — motor lock held: %s", e)
            return 3
        except Exception as e:
            log.exception("subconscious crashed: %s", e)
            return 2
        log.info("subconscious stopped cleanly")
        return 0


def _install_sigterm_handler(svc: SubconsciousService) -> None:
    def _handler(signum, frame):
        log.info("got signal %s — stopping", signum)
        svc.stop()
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

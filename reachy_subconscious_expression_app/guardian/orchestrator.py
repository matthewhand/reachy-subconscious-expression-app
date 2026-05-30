"""Guardian orchestrator — sleep/wake state machine + thread lifecycle."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .. import live_contracts
from ..capabilities import HELP_WAKE_MODEL, build_capability_announcement
from ..conscious.conv_activity import conversation_activity_age_s
from ..personas import (
    current_persona,
    default_persona,
    on_persona_changed,
    persona_for_wake,
    set_current_persona,
)
from ..queue import DesiresQueue
from ..schema import MotionDesire
from ..subconscious.service import SubconsciousService
from ..subconscious.state_machine import State, StateMachine
from ..tts import wake_cache as _wake_cache
from ..wakewords import registry as wakeword_registry
from ..wakewords.listener import WakeWordListener
from ..wakewords.registry import DEFAULT_WAKE

log = logging.getLogger("guardian")


# Short, varied utterances the robot speaks on wake so it doesn't become
# the same "Hello." every single time. Kept tight (<=4 syllables) so the
# user gets the ack fast — the goal is "I heard you", not a speech.
# Sequenced via the module-level _GREETING_CURSOR so adjacent wakes pick
# different lines; on every wake we advance one position. Persona-agnostic
# today (M26 persona voice still applies to whichever line is picked).
WAKE_GREETINGS: tuple[str, ...] = (
    "Yes?",
    "I'm here.",
    "What's up?",
    "Mm-hm?",
    "Go ahead.",
    "Listening.",
    "Yeah?",
)
_GREETING_CURSOR: list[int] = [0]  # mutable container so module-level updates persist


def _next_wake_greeting() -> str:
    """Pick the next greeting in sequence. Module-level cursor advances on
    each call so adjacent wakes pick different lines (cheaper than tracking
    "last shown" + random-with-exclusion). Wraps around the tuple."""
    idx = _GREETING_CURSOR[0] % len(WAKE_GREETINGS)
    _GREETING_CURSOR[0] = (idx + 1) % len(WAKE_GREETINGS)
    return WAKE_GREETINGS[idx]


# Default armed wake-word set. Per user direction (2026-05-29) we arm every
# persona wake-word EXCEPT `alexa` — each phrase summons a distinct persona
# (see personas.WAKE_TO_PERSONA) with its own voice + self-announcing greeting.
# `stop` is the stop-word (not a persona summon) and is excluded here.
# Override via the REACHY_WAKE_MODELS env var (CSV); unknown names warn + skip,
# all-unknown falls back to [DEFAULT_WAKE] so the listener always starts.
DEFAULT_WAKE_MODELS: list[str] = [
    DEFAULT_WAKE,           # okay_nabu  -> Nabu   (default)
    "okay_computer",       # okay_computer -> Computer
    "hey_luna",            # -> Luna
    "hey_mycroft",         # -> Mycroft
    "hey_home_assistant",  # -> Casey
    "choo_choo_homie",     # -> Homie
    # NOTE: `hey_monster` (-> Boris) is intentionally NOT armed. Its bundled
    # .tflite is incompatible with the pymicro_wakeword runtime — every audio
    # chunk raises `ValueError: can only convert an array of size 1 to a Python
    # scalar` (output tensor size != 1), so it can never fire and floods the
    # log. Boris stays selectable manually on the Personas tab; re-arm once a
    # working model ships (tracked in STATUS M67 notes).
]


def resolve_wake_models(
    env_value: str | None = None,
    available: dict | None = None,
) -> list[str]:
    """Parse REACHY_WAKE_MODELS (CSV) and validate names against the bundled set.

    Empty / unset → ``DEFAULT_WAKE_MODELS``. Unknown names log WARN and are
    dropped. If every name is unknown, falls back to ``[DEFAULT_WAKE]`` so the
    listener can still start (better one model than none).
    """
    if env_value is None:
        env_value = os.environ.get("REACHY_WAKE_MODELS", "")
    raw = [tok.strip() for tok in env_value.split(",") if tok.strip()]
    if not raw:
        return list(DEFAULT_WAKE_MODELS)
    if available is None:
        try:
            available = wakeword_registry.list_models()
        except Exception:
            log.exception("could not list wake models for validation; "
                          "using requested set as-is")
            return raw
    known = set(available.keys())
    valid: list[str] = []
    for name in raw:
        if name in known:
            valid.append(name)
        else:
            log.warning(
                "REACHY_WAKE_MODELS: unknown wake model %r — skipping "
                "(have %s)", name, sorted(known),
            )
    if not valid:
        log.warning(
            "REACHY_WAKE_MODELS=%r had no valid names; falling back to [%s]",
            env_value, DEFAULT_WAKE,
        )
        return [DEFAULT_WAKE]
    return valid


# Path the conscious thread (conv app, M11) writes to on every user/assistant
# event. Guardian reads its mtime for the inactivity watchdog. For M8 we tolerate
# the file not existing (treat as if no activity yet).
ACTIVITY_FILE = Path(os.environ.get(
    "REACHY_ACTIVITY_FILE", "/tmp/reachy-activity.ts"
))

DEFAULT_T_IDLE_SLEEP_S = float(os.environ.get("IDLE_SLEEP_SECONDS", "300"))  # 5 min
DEFAULT_T_SHUTDOWN_S = 10.0  # graceful subconscious shutdown timeout
# M77 — how often the supervisor checks the subconscious thread is alive and
# respawns it if it died (e.g. a transient ReachyMini connection drop). The
# subconscious is an in-process daemon thread with no systemd Restart=, so the
# guardian must watch it itself.
SUBCONSCIOUS_SUPERVISE_INTERVAL_S = float(
    os.environ.get("REACHY_SUBCONSCIOUS_SUPERVISE_S", "5"))

# M62 — folded-app wake-word lockout grace. In the folded app the conv loop
# runs continuously while the guardian sits in IDLE, so the state-machine
# disarm in wake() (which only fires SLEEPING->LISTENING) never runs and the
# wake-word would stay armed for the whole conversation — letting the robot's
# own TTS false-trigger it and contending with conv's own VAD for the mic.
# Instead we drive the arm state off the conversation-activity heartbeat
# (conv_activity): while a conversation touchpoint is fresher than this window
# the wake-word is disarmed; once the chat goes quiet past it the wake-word
# re-arms so the user can summon by voice again. Mirrors the subconscious
# motor-nap grace (REACHY_CONV_NAP_GRACE_S) so the two ride the same cadence.
WAKE_DISARM_CONV_GRACE_S = float(
    os.environ.get("REACHY_CONV_NAP_GRACE_S", "120"))


class ConsciousHook:
    """Pluggable interface to the conscious thread (the conv app).

    Default impl is a no-op so guardian works during dev. M11 will subclass to
    wire `systemctl start/stop reachy-mini-conversation` here.
    """

    def start(self) -> None:
        log.info("conscious-hook start (no-op default)")

    def stop(self) -> None:
        log.info("conscious-hook stop (no-op default)")

    def is_active(self) -> bool:
        """True iff a conversation is currently running.

        M76: the guardian's inactivity timer uses this to AVOID auto-sleeping
        mid-chat — while the conversation owns the interaction, *it* decides
        when the chat is over, not the guardian's coarse 5-min idle proxy.
        The no-op default is always inactive (dev/bench + the ``noop``
        containment hook), so idle-sleep behaves exactly as before when no
        real conv is wired.
        """
        return False


class SystemdConsciousHook(ConsciousHook):
    """M11 will use this to actually start/stop the conv service."""

    def __init__(self, service_name: str = "reachy-mini-conversation.service") -> None:
        self.service = service_name

    def start(self) -> None:
        try:
            subprocess.run(["sudo", "-n", "systemctl", "start", self.service],
                           check=False, capture_output=True, timeout=10)
            log.info("conscious systemd start: %s", self.service)
        except Exception:
            log.exception("conscious systemd start failed")

    def stop(self) -> None:
        try:
            subprocess.run(["sudo", "-n", "systemctl", "stop", self.service],
                           check=False, capture_output=True, timeout=10)
            log.info("conscious systemd stop: %s", self.service)
        except Exception:
            log.exception("conscious systemd stop failed")

    def is_active(self) -> bool:
        """M76: conversation is live iff the conv unit is ``active``.

        ``systemctl is-active`` is the source of truth — no dependency on the
        (currently unwired) conv-alive heartbeat / transcript contracts. No
        sudo needed for a read. Any failure (timeout, systemctl missing) →
        treat as inactive so a probe glitch can never PIN the robot awake
        forever; worst case we fall back to the plain idle-sleep timer.
        """
        try:
            r = subprocess.run(["systemctl", "is-active", self.service],
                               capture_output=True, text=True, timeout=5)
            return r.stdout.strip() == "active"
        except Exception:
            log.debug("conscious is_active probe failed; assuming inactive",
                      exc_info=True)
            return False


class Guardian:
    """Lifecycle orchestrator. Lives as long as the app runs."""

    def __init__(
        self,
        state: StateMachine | None = None,
        queue: DesiresQueue | None = None,
        conscious: ConsciousHook | None = None,
        wake_model: str | list[str] | None = None,
        t_idle_sleep_s: float = DEFAULT_T_IDLE_SLEEP_S,
        reachy: object | None = None,
        manage_wake_for_conversation: bool = False,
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
        # Back-compat: expose the first model as .wake_model so existing
        # callers that read it (e.g. log scrapers) keep working.
        self.wake_model = self.wake_models[0]
        self.t_idle_sleep_s = t_idle_sleep_s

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

        # M59.1 — publish the live state on every transition so the WebUI's
        # _state_guardian() can report the real listening/sleeping state
        # (it was hardcoded to "unknown" before this). on_change fires
        # synchronously inside StateMachine.transition() after the lock is
        # released; our listener is best-effort and never raises.
        self.state.on_change(self._on_state_change)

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

    def _disarm_wake_word(self) -> None:
        """M59.7 — pause the wake-word listener (conversation active).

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
        """M59.7 — resume the wake-word listener (no conversation active)."""
        if self._listener is None:
            return
        try:
            self._listener.resume()
        except Exception:
            log.debug("arm wake-word failed (non-fatal)", exc_info=True)

    def _reconcile_wake_arm_for_conversation(self) -> None:
        """Folded-app (M62) wake-word lockout, driven by conversation activity.

        Background: the state-machine disarm in ``wake()`` only fires on the
        SLEEPING->LISTENING path. In the folded app the conv loop runs
        continuously while the guardian sits in IDLE (``is_active()`` stays true
        so the inactivity timer never sleeps), so that disarm never runs and the
        wake-word would stay armed for the whole conversation — the robot's own
        TTS could false-trigger it and it contends with conv's VAD for the mic.

        So while awake we drive the arm state off the conversation-activity
        heartbeat instead: a touchpoint fresher than the grace window means a
        chat is live -> disarm; a stale heartbeat means the chat has gone quiet
        -> re-arm so the user can summon by voice again. SLEEPING is left alone:
        sleep()/wake() own arming there, and a sleeping listener MUST stay armed
        as the mic-driven path back to IDLE.

        Opt-in (``manage_wake_for_conversation``): the standalone guardian's conv
        runs as a separate systemd process that never stamps the heartbeat, so
        this would read every chat as "quiet" and fight the wake()/sleep() arm
        logic. Only the folded app, whose ConvMovementBridge stamps the
        heartbeat, turns this on.
        """
        if not self._manage_wake_for_conv:
            return
        if self._listener is None or self.state.current == State.SLEEPING:
            return
        conv_live = conversation_activity_age_s() < WAKE_DISARM_CONV_GRACE_S
        try:
            armed = self._listener.is_armed()
        except Exception:
            log.debug("is_armed probe failed (non-fatal)", exc_info=True)
            return
        if conv_live and armed:
            log.info("conversation live — disarming wake-word (folded lockout)")
            self._disarm_wake_word()
            self._publish_state()
        elif not conv_live and not armed:
            log.info("conversation quiet — re-arming wake-word")
            self._arm_wake_word()
            self._publish_state()

    def _publish_state(self, state_value: str | None = None) -> None:
        """Best-effort publish of the current lifecycle state (M59.1).

        Wrapped so a write failure (e.g. /tmp not writable) can never crash a
        transition or the poll loop. ``write_guardian_state`` is itself
        no-raise, but the State→str conversion + listener invocation are
        belt-and-braces guarded here too.
        """
        try:
            cur = state_value if state_value is not None else self.state.current.value
            live_contracts.write_guardian_state(
                cur, wake_word_armed=self._wake_word_armed(),
            )
        except Exception:
            log.debug("publish guardian state failed (non-fatal)", exc_info=True)

    def _on_state_change(self, from_state, to_state) -> None:
        """StateMachine.on_change listener — publish the new state (M59.1)."""
        try:
            self._publish_state(to_state.value)
        except Exception:
            log.debug("on_state_change publish failed (non-fatal)", exc_info=True)

    def run(self) -> int:
        """Blocking; runs until stopped."""
        log.info("guardian starting (initial state=%s)", self.state.current.value)

        # Wake-word listener is always alive — even while SLEEPING. That's the
        # mic-driven path back to IDLE. Pass the full list so all configured
        # wake models load in parallel (default pair: okay_nabu + okay_computer).
        self._listener = WakeWordListener(
            self.wake_models, on_detected=self._on_wake_event,
        )
        self._listener.start()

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
            self.conscious.start()
            # M74 — on boot (awake), wake-animate + announce the full set of
            # available wake-words and what each one does. Best-effort: a
            # failure here must never block the run loop. The subconscious we
            # just spawned drains these desires once it has energised the
            # motors + connected.
            try:
                self._enqueue_wake_ack_flick()
                self._enqueue_announce_desire(
                    self._capability_announcement(), reason="boot",
                )
            except Exception:
                log.exception("boot announce enqueue failed (non-fatal)")

        # Main loop just waits; the work happens in event handlers.
        while not self._stop.is_set():
            self._stop.wait(1.0)

        log.info("guardian stopping")
        self._stop_subconscious()
        if self._listener is not None:
            self._listener.stop()
        return 0

    def stop(self) -> None:
        self._stop.set()

    def sleep(self, reason: str = "manual") -> bool:
        """Transition to SLEEPING.

        M73: serialised under ``_lifecycle_lock`` so it can't interleave with a
        concurrent ``wake()`` from the wake-word thread (which would otherwise
        respawn the subconscious we're tearing down).
        """
        with self._lifecycle_lock:
            if self.state.current == State.SLEEPING:
                log.info("sleep: already SLEEPING")
                return True
            log.info("sleep: entering SLEEPING (reason=%s)", reason)
            # 1. tell conscious to close (no-op in default hook)
            self.conscious.stop()
            # 2. graceful stop subconscious
            self._stop_subconscious()
            # 3. M59.7 — the conversation is gone: re-arm the wake-word so
            # SLEEPING is once again the mic-driven path back to IDLE. Re-arm
            # BEFORE the transition so the published state carries
            # wake_word_armed=True.
            self._arm_wake_word()
            # 4. mark state
            return self.state.transition(State.SLEEPING, reason=f"sleep:{reason}")

    def wake(self, reason: str = "manual") -> bool:
        """Transition out of SLEEPING into LISTENING (with subconscious back up).

        M73: serialised under ``_lifecycle_lock``. The SLEEPING guard is now
        re-checked *inside* the lock so two wake events (or a wake racing a
        sleep) can't both pass the check and double-spawn the subconscious.
        """
        with self._lifecycle_lock:
            if self.state.current != State.SLEEPING:
                log.info("wake: not SLEEPING (current=%s); ignoring", self.state.current.value)
                return False
            log.info("wake: leaving SLEEPING (reason=%s)", reason)
            # 1. transition state first
            if not self.state.transition(State.IDLE, reason=f"wake:{reason}"):
                return False
            # 2. respawn subconscious; motors will be re-energized on connect
            self._spawn_subconscious()
            # 3. enqueue a wake intent so the user knows we heard them — gesture
            # PLUS a short varied utterance. The greeting cycles through
            # WAKE_GREETINGS so adjacent wakes don't repeat the same line. Pre-fix
            # behaviour was a silent gesture only; user feedback was "have it say
            # something on wake".
            self._enqueue_greet_desire(reason=f"wake:{reason}")
            # 4. tell conscious to (re)start
            self.conscious.start()
            # 5. M59.7 — the conversation is now active: disarm the wake-word
            # so mic frames stop being routed to the detectors (the conv
            # backend's VAD listens to the user from here; our own TTS would
            # otherwise false-trigger it). Disarm BEFORE the LISTENING
            # transition so the state it publishes carries wake_word_armed=False.
            self._disarm_wake_word()
            # 6. move to LISTENING
            self.state.transition(State.LISTENING, reason=f"wake:{reason}:listening")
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
        log.debug("enqueue greet desire (reason=%s persona=%s voice=%s)",
                  reason, getattr(p, "name", "?"), voice)
        self.queue.enqueue(MotionDesire(
            source="reaction", intent="greet", prosody="warm",
            intensity=0.4, duration_hint_s=1.0,
            announce_text=text,
            announce_voice=voice,
        ))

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

    def _enqueue_announce_desire(self, text: str, *, reason: str) -> None:
        """Enqueue a spoken-announcement desire (gesture + TTS), in the default
        persona's neutral voice — used for the boot announce and the help word.

        Distinct from ``_enqueue_greet_desire`` (a persona self-announcing on
        wake): this is *Reachy itself* listing what it can do, so it always
        uses the default persona's voice + welcoming gesture regardless of
        which character is current.
        """
        try:
            p = default_persona()
            voice = p.voice
            gesture = p.wake_emotion
        except Exception:
            log.exception("default_persona() failed; announcing without voice/gesture")
            voice = None
            gesture = None
        log.info("enqueue announce desire (reason=%s, %d chars)", reason, len(text))
        kwargs = dict(
            source="reaction", intent="greet", prosody="warm",
            intensity=0.5, duration_hint_s=2.0,
            announce_text=text, announce_voice=voice,
        )
        if gesture:
            kwargs["primitives"] = [gesture]
        self.queue.enqueue(MotionDesire(**kwargs))

    def _handle_help_wake(self, model_name: str) -> None:
        """M74 — the 'help' action-wakeword: animate + announce capabilities
        WITHOUT switching persona or starting a conversation.

        From SLEEPING it wakes just enough to speak (energise + go IDLE) but
        deliberately does NOT call ``conscious.start()`` (no conversation) and
        does NOT disarm the wake-word — so after the announce the inactivity
        timer will return it to sleep on its own. From IDLE it just animates +
        announces. Mid-interaction states are ignored (the mic is disarmed
        during a conversation per M59.7, so we normally won't even get here).
        """
        with self._lifecycle_lock:
            cur = self.state.current
            if cur in (State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED):
                log.info("help wake ignored mid-interaction (state=%s)", cur.value)
                return
            if cur == State.SLEEPING:
                log.info("help wake from SLEEPING: waking to announce (no conv)")
                if not self.state.transition(State.IDLE, reason=f"help:{model_name}"):
                    return
                self._spawn_subconscious()
            self._enqueue_wake_ack_flick()
            self._enqueue_announce_desire(
                self._capability_announcement(), reason=f"help:{model_name}",
            )
        try:
            self.touch_activity()
        except Exception:
            log.exception("touch_activity failed in help wake")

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
            if self.state.current == State.SLEEPING:
                continue
            # M62 — keep the wake-word locked out while a conversation is live
            # (folded app only; no-op otherwise). Done outside the lifecycle
            # lock: arm/disarm touch only the listener, which is independently
            # thread-safe, and we don't want to hold the lock across it.
            self._reconcile_wake_arm_for_conversation()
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

    def _on_wake_event(self, model_name: str, score: float) -> None:
        """Called by the wake-word listener thread on detection."""
        log.info("WAKE event: model=%s score=%.2f state=%s",
                 model_name, score, self.state.current.value)
        # M74 — the 'help' action-wakeword does NOT switch persona or start a
        # conversation; it just animates + announces the available wake-words.
        # Bound to okay_computer for now (see capabilities.HELP_WAKE_MODEL).
        if model_name == HELP_WAKE_MODEL:
            self._handle_help_wake(model_name)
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
            self.wake(reason=f"wakeword:{model_name}")
        elif state0 == State.IDLE:
            # User is summoning while we're already awake-but-not-listening.
            # Re-enqueue a greet desire (so they get audible acknowledgement)
            # AND if conv-app isn't alive, (re)start it via ConsciousHook.
            # Also bump the activity file so the inactivity timer resets —
            # the user is clearly active. We deliberately do NOT change state
            # here: IDLE already means "awake, ready to listen".
            log.info("re-greet from IDLE (wake=%s)", model_name)
            self._enqueue_greet_desire(reason=f"wakeword-idle:{model_name}")
            self.conscious.start()
            try:
                self.touch_activity()
            except Exception:
                log.exception("touch_activity failed in IDLE wake branch")
        # else: in LISTENING/THINKING/SPEAKING/MUTED — user is mid-interaction.
        # Don't interrupt; just log. Future M11 work can decide policy.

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
        log.info("inactivity-timer started (T_idle_sleep=%.0fs)", self.t_idle_sleep_s)
        while not self._stop.is_set():
            self._stop.wait(min(self.t_idle_sleep_s / 5, 30.0))
            if self._stop.is_set():
                return
            if self.state.current == State.SLEEPING:
                continue
            # M76: never auto-sleep mid-conversation. While the conv app is
            # running it owns end-of-chat detection; the guardian's 5-min idle
            # timer is just a proxy for "no interaction" and must defer. Keep
            # the activity clock fresh so a FULL idle window elapses after the
            # chat actually ends before we sleep (grace period).
            if self._chat_active():
                self.touch_activity()
                continue
            age = self.last_user_event_age()
            if age > self.t_idle_sleep_s:
                log.info("inactivity-timer: idle for %.0fs > %.0fs — sleeping",
                         age, self.t_idle_sleep_s)
                self.sleep(reason="inactivity-timer")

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

    # Backwards-compat alias so any external caller (tests, other modules)
    # that still references _watchdog_loop keeps working. Schedule for
    # removal after one release cycle.
    _watchdog_loop = _inactivity_loop

    def _request_poll_loop(self) -> None:
        """Poll the guardian-request file for control verbs from the WebUI.

        Verbs (M8 sleep/wake + M59 e-stop pair):
          * ``sleep``         — animate to rest, then disable (existing M8).
          * ``wake``          — leave SLEEPING, re-energize (existing M8).
          * ``kill_motors``   — M59.4: disable motors NOW, no goto_sleep.
          * ``terminate_conv``— M59.5: SIGTERM the conv process, re-arm wakeword.

        Path is env-overridable (REACHY_GUARDIAN_REQUEST_FILE) via
        live_contracts. We read the file ourselves (not consume_guardian_request)
        so the legacy two-line ``action\\nreason`` payload the WebUI writes
        still parses; the first token is the verb.
        """
        while not self._stop.is_set():
            self._stop.wait(1.0)
            if self._stop.is_set():
                continue
            request_file = live_contracts.guardian_request_file()
            if not request_file.exists():
                continue
            try:
                lines = request_file.read_text().splitlines()
                request_file.unlink()  # consume
                if not lines:
                    continue
                # M71: line 0 may carry an inline arg as ``verb:arg``
                # (e.g. simulate_wake:okay_nabu). The legacy 4 verbs have no
                # colon, so they parse unchanged.
                action, _, arg = lines[0].strip().partition(":")
                action = action.strip()
                arg = arg.strip() or None
                reason = lines[1].strip() if len(lines) > 1 else "request"
                self._handle_request_verb(action, reason, arg=arg)
            except Exception:
                log.exception("request poll iteration failed")

    def _handle_request_verb(self, action: str, reason: str = "request",
                             *, arg: str | None = None) -> None:
        """Dispatch a single control verb. Never raises (caller is the loop)."""
        try:
            if action == live_contracts.VERB_SLEEP:
                self.sleep(reason=f"request:{reason}")
            elif action == live_contracts.VERB_WAKE:
                self.wake(reason=f"request:{reason}")
            elif action == live_contracts.VERB_KILL_MOTORS:
                self.kill_motors(reason=f"request:{reason}")
            elif action == live_contracts.VERB_TERMINATE_CONV:
                self.terminate_conv(reason=f"request:{reason}")
            elif action == live_contracts.VERB_SIMULATE_WAKE:
                # M71: operator-simulated wake-word — run the full wake path
                # for the requested model (arg), score=1.0 as if mic-detected.
                model = arg or (self.wake_models[0] if self.wake_models else "okay_nabu")
                self._on_wake_event(model, score=1.0)
            else:
                log.warning("unknown guardian request action: %r", action)
        except Exception:
            log.exception("handling verb %r failed", action)

    # ---- M59.4 / M59.5 e-stop verbs -------------------------------------

    def kill_motors(self, reason: str = "manual") -> bool:
        """M59.4 — disable motors NOW with NO goto_sleep animation.

        Delegates the actual ``disable_motors()`` to the subconscious motor
        owner (M1.7 single owner: we must NOT open a second ReachyMini). The
        owner clears the desires queue + disables on its next loop tick. We
        do NOT change the lifecycle state here — kill_motors is a motor
        e-stop, not a sleep; the state machine stays where it is so a
        subsequent desire/wake still routes normally.
        """
        log.warning("kill_motors verb (reason=%s): signalling motor owner "
                    "to disable (no animation)", reason)
        subc = self._subconscious
        if subc is None:
            log.warning("kill_motors: no subconscious running; nothing to disable")
            return False
        try:
            subc.request_kill_motors()
        except Exception:
            log.exception("kill_motors: request_kill_motors raised")
            return False
        return True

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
        # M59.7 — the conversation process is dead, so re-arm the wake-word
        # (route mic frames to the detectors again) — this is terminate_conv's
        # whole purpose: let the user re-summon by voice. Do it before the
        # re-arm transitions so the published state carries wake_word_armed=True.
        self._arm_wake_word()
        # Re-arm: normalise to a listening state if we're awake. From a
        # mid-interaction state (LISTENING/THINKING/SPEAKING) drop back to
        # IDLE first (the only legal common ancestor), then to LISTENING.
        try:
            cur = self.state.current
            if cur == State.SLEEPING:
                # Asleep: nothing to re-arm beyond re-publishing armed state.
                pass
            elif cur == State.LISTENING:
                pass  # already armed + listening
            else:
                if cur != State.IDLE:
                    self.state.transition(State.IDLE, reason=f"terminate_conv:{reason}")
                self.state.transition(
                    State.LISTENING, reason=f"terminate_conv:{reason}:rearm",
                )
        except Exception:
            log.exception("terminate_conv: re-arm transition failed")
        # Belt-and-braces explicit publish (transitions already publish via
        # the listener, but if we took no transition we still want a fresh
        # wake_word_armed=True heartbeat out).
        self._publish_state()
        return True

    # ---- M55.2 wake-greeting cache --------------------------------------

    def _prebuild_wake_cache_worker(self) -> None:
        """Background thread: synth every WAKE_GREETING under the current
        persona's voice and store the WAV in the in-memory + on-disk cache.

        Tolerant of every failure mode: missing piper engine, voice load
        failure, disk-write failure. The motion executor falls through to
        normal synth on cache miss, so the only consequence of a failed
        prebuild is "first wake is slow" — exactly the pre-M55.2 status quo.
        """
        try:
            from ..tts.engines import get_engine

            engine_id, eng = get_engine("piper")
            try:
                persona = current_persona()
                voice = persona.voice
            except Exception:
                log.exception("wake-cache: could not resolve current persona; aborting prebuild")
                return

            self._last_prebuilt_voice = voice  # persona-change detection

            def _synth(text: str, vid: str):
                return eng.synthesize_to_wav(text, voice=vid)

            log.info("wake-cache prebuild starting (engine=%s voice=%s, %d phrases)",
                     engine_id, voice, len(WAKE_GREETINGS))
            _wake_cache.prebuild_wake_cache(WAKE_GREETINGS, voice, synth_fn=_synth)
        except Exception:
            log.exception("wake-cache prebuild worker crashed (degraded; "
                          "first wakes will pay live-synth latency)")

    def _on_persona_changed(self, new_persona) -> None:
        """personas.on_persona_changed callback. Re-uses the lazy path."""
        try:
            self.maybe_resynth_wake_cache()
        except Exception:
            log.exception("_on_persona_changed: re-synth dispatch failed")

    def maybe_resynth_wake_cache(self) -> bool:
        """Re-synth the wake cache if the persona's voice has changed.

        Lazy re-synth strategy: callers (the wake-event handler) invoke this
        before serving a greeting; if the persona on disk now points to a
        different voice than the one we prebuilt under, we clear + restart
        the prebuild in a background thread. Returns True if a re-synth was
        kicked off, False if the cache is already current.

        Cheap to call from the hot path — only the persona-voice lookup
        runs synchronously; the actual re-synth is async.
        """
        try:
            persona = current_persona()
            voice = persona.voice
        except Exception:
            log.debug("maybe_resynth_wake_cache: persona lookup failed", exc_info=True)
            return False
        last = getattr(self, "_last_prebuilt_voice", None)
        if last == voice:
            return False
        log.info(
            "wake-cache: persona voice changed (%s -> %s); clearing + re-synth",
            last, voice,
        )
        try:
            _wake_cache.clear_cache()
        except Exception:
            log.exception("wake-cache clear failed; continuing with rebuild anyway")
        # Stamp the new voice immediately so a flurry of wakes during the
        # in-flight rebuild doesn't spawn N parallel rebuilds.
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

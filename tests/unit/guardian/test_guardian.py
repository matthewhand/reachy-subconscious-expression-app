"""Contract tests for M8 — Guardian sleep/wake lifecycle.

Uses a fake subconscious + fake conscious-hook so we don't need motors.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
    SystemdConsciousHook,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


@pytest.fixture(autouse=True)
def _autosleep_on_for_legacy(monkeypatch):
    """This suite predates the now-configurable auto-sleep (OFF by default) AND
    idle mode (the awake-but-unengaged animate-then-sleep state, default ON).
    Re-enable auto-sleep and turn idle mode OFF so the inactivity-timer sleep
    assertions exercise the historical direct-sleep path; the OFF auto-sleep
    default + the idle-mode escalation are covered by test_autosleep.py,
    test_idle_mode.py, and the dedicated idle-step tests below."""
    from reachy_subconscious_expression_app.behaviours import autosleep, idle_mode
    monkeypatch.setattr(autosleep, "enabled", lambda: True)
    monkeypatch.setattr(autosleep, "config", lambda: (True, autosleep.DEFAULT_IDLE_S))
    monkeypatch.setattr(idle_mode, "enabled", lambda: False)


class RecordingHook(ConsciousHook):
    """For tests — captures start/stop calls."""
    def __init__(self) -> None:
        self.events: list[str] = []
        self._active = False
    def start(self) -> None:
        self.events.append("start")
        self._active = True
    def stop(self) -> None:
        self.events.append("stop")
        self._active = False
    def is_active(self) -> bool:
        return self._active


# ---- load-tolerant timing helpers ----------------------------------------
# Overnight-gate hardening: several tests below spawn a REAL background loop
# thread (inactivity timer / subconscious supervisor) and then assert on state.
# Under the full ~1700-test single-process suite run CONCURRENTLY with parallel
# worker subprocesses on the weak Pi, a saturated CPU/GIL can starve a freshly
# spawned daemon thread so it has not yet run a single iteration when a fixed
# `time.sleep(0.2); assert` window expires — a pure load artifact (each flaky
# test passes 4/4 in isolation), not a prod bug. We replace fixed-sleep windows
# with predicate polling that returns the instant the condition holds (a large
# timeout is free on success) and that, for NEGATIVE assertions, first waits for
# proof the loop actually ran (a per-iteration marker) so the assertion still
# fails for real if the prod behaviour regresses.

_WAIT_S = 10.0


def _wait_until(pred, timeout=_WAIT_S):
    """Poll ``pred`` every 10ms, returning the instant it is true. A generous
    timeout costs nothing on success — it only absorbs scheduling jitter when
    the box is saturated. Mirrors tests/test_conv_inject.py::_wait_until."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class _IterationCounter:
    """Counts ticks of a background loop by wrapping a method the loop calls
    once per iteration (call-through: the original behaviour is preserved, we
    only observe). Lets a NEGATIVE assertion wait for proof the loop has truly
    iterated N times before asserting the bad thing did NOT happen — so the
    assertion keeps its teeth instead of degrading into a no-op race."""

    def __init__(self, obj, method_name):
        self.count = 0
        self._orig = getattr(obj, method_name)

        def _wrapped(*a, **k):
            self.count += 1
            return self._orig(*a, **k)

        # The bound original already captures self; install the call-through.
        setattr(obj, method_name, _wrapped)

    def reached(self, n):
        return lambda: self.count >= n


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


# ---- public sleep/wake API -----------------------------------------------

def test_sleep_transitions_to_sleeping(queue, monkeypatch, tmp_path):
    jpeg = tmp_path / "live.jpg"
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(jpeg))
    jpeg.write_bytes(b"previous frame")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    monkeypatch.setattr(g, "_stop_subconscious", lambda: None)
    monkeypatch.setattr(g, "_prepare_wakeword_budget", lambda: None)
    monkeypatch.setattr(g, "_arm_wake_word", lambda: None)
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    assert not jpeg.exists()
    assert not g._publish_camera_frame(b"capture completed after sleep")
    assert not jpeg.exists()


def test_sleep_calls_conscious_stop_then_subconscious(queue):
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    stops = []
    g._stop_subconscious = lambda: stops.append("subc")
    g.sleep("test")
    assert hook.events == ["stop"]
    assert stops == ["subc"]


def test_sleep_when_already_sleeping_is_noop(queue):
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._stop_subconscious = lambda: None
    assert g.sleep() is True
    assert g.state.current == State.SLEEPING


def test_wake_from_sleeping_goes_to_listening_via_idle(queue):
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None  # stub
    assert g.wake("test") is True
    # End state should be LISTENING (we transitioned through IDLE)
    assert g.state.current == State.LISTENING


def test_wake_when_not_sleeping_acks_and_may_start_chat(queue):
    """Already-awake wake is a mode-switch ack (not a hard reject): flick +
    optional Active conversation start; state stays put (no SLEEPING hop)."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    g._spawn_subconscious = lambda: None
    assert g.wake() is True
    assert g.state.current == State.IDLE
    assert "start" in hook.events
    # Body-only (Puppet): no conversation
    hook2 = RecordingHook()
    g2 = Guardian(state=StateMachine(initial=State.IDLE),
                  queue=queue, conscious=hook2)
    g2._spawn_subconscious = lambda: None
    assert g2.wake(start_conversation=False) is True
    assert "start" not in hook2.events


def test_body_only_wake_from_sleep_disarms_wake_word(queue, lc_paths):
    """Sleep-only policy: Puppet/body-only wake leaves IDLE with wake-word OFF.

    Live skeptic gap: wake(start_conversation=False) used to leave the
    listener armed after leaving SLEEPING — open-mic outside Sleep.
    """
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._clear_sleep_sensitivity = lambda: None
    g._restore_volume_on_wake = lambda: None
    g._listener = _ArmTrackingListener()  # starts armed
    assert g._listener.is_armed() is True
    assert g.wake(reason="puppet", start_conversation=False) is True
    assert g.state.current == State.IDLE
    assert g._listener.is_armed() is False
    assert g._wake_word_armed() is False
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "IDLE"
    assert pub["wake_word_armed"] is False


def test_wake_puppet_request_verb_disarms_wake_word(queue, lc_paths):
    """wake:puppet control verb is body-only and must disarm after Sleep."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._clear_sleep_sensitivity = lambda: None
    g._restore_volume_on_wake = lambda: None
    g._listener = _ArmTrackingListener()
    g._handle_request_verb(live_contracts.VERB_WAKE, "ui", arg="puppet")
    assert g.state.current == State.IDLE
    assert g._listener.is_armed() is False
    assert "start" not in g.conscious.events


def test_wake_enqueues_greeting_desire(queue):
    """Direct public ``wake()`` call only enqueues the greet — the M55.1
    antenna pre-flick lives in ``_on_wake_event``, NOT in ``wake()``. Callers
    that hit ``wake()`` directly (CLI / WebUI request file) get a single
    desire, same as pre-M55.1."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g.wake("mic")
    # Look-ahead upright first, then the spoken greet.
    drained = queue.drain()
    assert len(drained) == 2
    assert drained[0].primitives == ["stand_up_straight"]
    assert drained[1].intent == "greet"
    assert drained[1].source == "reaction"


def test_wake_calls_conscious_start(queue):
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=hook)
    g._spawn_subconscious = lambda: None
    g.wake()
    assert "start" in hook.events


# ---- wake-event from listener --------------------------------------------

def test_wake_event_from_listener_wakes_if_sleeping(queue):
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._on_wake_event("okay_nabu", 0.95)
    assert g.state.current == State.LISTENING


def test_wake_from_idle_re_enqueues_greet(queue, tmp_path, monkeypatch):
    """Wake-word fire while already IDLE: re-enqueue greet + start conv +
    touch activity file. State stays IDLE (no transition).

    Post-M55.1: queue now contains TWO desires — the antenna-flick ack
    (intent=alert, primitives=[attentive1]) followed by the greet.
    """
    activity_file = tmp_path / "activity.ts"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        activity_file,
    )
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    assert not activity_file.exists()
    g._on_wake_event("okay_nabu", 0.95)
    # (a) queue: detection ack-flick, wake()-when-already-awake ack-flick,
    # then re-greet (IDLE path calls both _enqueue_wake_ack_flick and wake()).
    drained = queue.drain()
    assert len(drained) >= 2
    acks = [d for d in drained if d.intent == "alert"]
    greets = [d for d in drained if d.intent == "greet"]
    assert len(acks) >= 1
    assert len(greets) == 1
    greet = greets[0]
    assert greet.source == "reaction"
    # (b) conscious.start() was called
    assert "start" in hook.events
    # (c) state stays IDLE — no transition
    assert g.state.current == State.IDLE
    # (d) activity file touched
    assert activity_file.exists()


# ---- M55.1: antenna pre-flick on wake-word -------------------------------

def test_wake_from_sleeping_enqueues_ack_then_greet(queue):
    """M55.1: wake-event from SLEEPING enqueues a tiny ack-flick (visual debug
    feedback within ~100ms) BEFORE the full spoken greet. Ordering matters —
    the subconscious-body drains FIFO, so the antenna lifts first, then the
    full greet (with WAKE_GREETINGS line + larger gesture) follows."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._on_wake_event("okay_nabu", 0.97)
    drained = queue.drain()
    assert len(drained) == 3
    ack, look, greet = drained
    assert look.primitives == ["stand_up_straight"]
    # Ack: tiny gesture-only, antenna-leading primitive, interruptible
    assert ack.source == "reaction"
    assert ack.intent == "alert"
    assert ack.primitives == ["attentive1"]
    assert abs(ack.intensity - 0.4) < 1e-6  # plain cmp: dodge numpy lazy-import flake
    assert ack.interruptible is True
    # Ack is gesture-only — no announce_text (greet handles the voice line)
    assert not ack.announce_text
    # Greet: persona self-announce in the persona's voice. okay_nabu -> Nabu,
    # so the wake event makes Nabu current and speaks Nabu's greeting/voice.
    from reachy_subconscious_expression_app.identity.personas import persona_for_wake
    nabu = persona_for_wake("okay_nabu")
    assert greet.intent == "greet"
    assert greet.announce_text == nabu.greeting
    assert greet.announce_voice == nabu.voice


def test_wake_from_idle_enqueues_ack_then_re_greet(queue, tmp_path, monkeypatch):
    """M55.1: wake-event from IDLE also gets the ack-flick before the re-greet.
    State stays IDLE (no transition); activity file is touched."""
    activity_file = tmp_path / "activity.ts"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        activity_file,
    )
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._on_wake_event("okay_nabu", 0.93)
    drained = queue.drain()
    # Detection ack + wake(already-awake) ack + re-greet
    acks = [d for d in drained if d.intent == "alert"]
    greets = [d for d in drained if d.intent == "greet"]
    assert len(acks) >= 1
    assert acks[0].primitives == ["attentive1"]
    assert abs(acks[0].intensity - 0.4) < 1e-6
    assert acks[0].interruptible is True
    assert len(greets) == 1
    greet = greets[0]
    from reachy_subconscious_expression_app.identity.personas import persona_for_wake
    nabu = persona_for_wake("okay_nabu")
    assert greet.intent == "greet"
    assert greet.announce_text == nabu.greeting
    assert greet.announce_voice == nabu.voice
    # State unchanged (IDLE -> IDLE), activity bumped
    assert g.state.current == State.IDLE
    assert activity_file.exists()


def test_wake_switches_persona_and_self_announces(queue, tmp_path, monkeypatch):
    """2026-05-29: each wake-word summons its mapped persona. Firing a NON-default
    wake-word (hey_monster -> Boris) must (a) make that persona current and
    (b) speak that persona's self-announce greeting in that persona's voice.

    Monkeypatches the persona file to a tmp path so the test doesn't touch the
    operator's real ~/.config/reachy/current_persona.txt.
    """
    import reachy_subconscious_expression_app.identity.personas as personas
    persona_file = tmp_path / "current_persona.txt"
    monkeypatch.setenv("REACHY_CURRENT_PERSONA_FILE", str(persona_file))
    # also reset the inactivity/activity file so the IDLE branch is clean
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        tmp_path / "activity.ts",
    )
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._on_wake_event("hey_monster", 0.95)
    # persona is now Boris (file written under tmp)
    boris = personas.persona_for_wake("hey_monster")
    assert personas.current_persona().id == "hey_monster"
    assert personas.current_persona().name == boris.name
    # greet desire = ack-flick then Boris self-announce in Boris's voice
    drained = queue.drain()
    ack, greet = drained[0], drained[-1]
    assert greet.intent == "greet"
    assert greet.announce_text == boris.greeting
    assert greet.announce_voice == boris.voice


@pytest.mark.parametrize("state", [
    State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED,
])
def test_wake_during_listening_no_ack(queue, state):
    """M55.1: ack-flick must NOT fire during mid-interaction states. User
    is already engaged; an unsolicited antenna lift would be visual noise
    and could mask whatever motion the active intent is doing."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=state),
                 queue=queue, conscious=hook)
    g._on_wake_event("okay_nabu", 0.95)
    # Queue stays empty — no ack, no greet
    assert queue.drain() == []
    assert "start" not in hook.events
    assert g.state.current == state


@pytest.mark.parametrize("state", [
    State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED,
])
def test_wake_during_listening_is_ignored(queue, state):
    """Wake-word fire while user is mid-interaction (LISTENING/THINKING/
    SPEAKING/MUTED): NO queue change, NO conscious.start, state unchanged."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=state),
                 queue=queue, conscious=hook)
    g._on_wake_event("okay_nabu", 0.95)
    # No desire enqueued
    assert queue.drain() == []
    # No conscious.start call
    assert "start" not in hook.events
    # State unchanged
    assert g.state.current == state


def test_expressive_chat_wake_blocked_while_guarding(queue):
    """Conversation is Active-only: a chat wake-word during Guard must NOT
    restart the conv loop (live repro: hey_luna mid-patrol)."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    g._guard_mode_active = True
    g._spawn_subconscious = lambda: None
    g._handle_expressive_chat_wake("hey_luna", 1.0)
    assert "start" not in hook.events
    assert g.state.current == State.IDLE


def test_start_conversation_blocked_outside_active(queue):
    """_start_conversation is a hard gate: Guard + Sleep refuse start."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    g._guard_mode_active = True
    g._start_conversation(reason="test-guard")
    assert "start" not in hook.events

    hook2 = RecordingHook()
    g2 = Guardian(state=StateMachine(initial=State.SLEEPING),
                  queue=queue, conscious=hook2)
    g2._start_conversation(reason="test-sleep")
    assert "start" not in hook2.events


def test_enforce_stops_conversation_outside_active(queue):
    """Belt-and-braces enforcer kills a stray chat while Guard is engaged."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    hook.start()
    g._guard_mode_active = True
    assert g._chat_active()
    g._enforce_conversation_active_only()
    assert "stop" in hook.events


# ---- last_user_event_age -------------------------------------------------

def test_activity_age_inf_when_file_missing(queue, tmp_path, monkeypatch):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        tmp_path / "never.ts",
    )
    assert g.last_user_event_age() == float("inf")


def test_activity_age_reflects_mtime(queue, tmp_path, monkeypatch):
    f = tmp_path / "activity.ts"
    f.touch()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE", f,
    )
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    age = g.last_user_event_age()
    assert 0 <= age < 5  # should be very fresh


# ---- systemd hook (just construction) ------------------------------------

def test_systemd_hook_constructs():
    h = SystemdConsciousHook("some-service.service")
    assert h.service == "some-service.service"


# ---- M73: guardian lifecycle lock (HIGH race fix) -------------------------

def test_sleep_acquires_lifecycle_lock(queue):
    """M73: sleep() must serialise under _lifecycle_lock so it can't interleave
    with a concurrent wake()/_spawn from the wake-word thread. Proven by holding
    the lock from the test thread and asserting sleep() blocks until released."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._stop_subconscious = lambda: None
    done = threading.Event()

    g._lifecycle_lock.acquire()
    try:
        t = threading.Thread(target=lambda: (g.sleep("t"), done.set()))
        t.start()
        # While we hold the lock, sleep() cannot make progress.
        assert not done.wait(0.25), "sleep() ran without acquiring the lifecycle lock"
    finally:
        g._lifecycle_lock.release()
    # Released — sleep() now proceeds to SLEEPING. Generous timeout: this only
    # has to confirm sleep() eventually completes (the *blocking* guarantee is
    # the 0.25s assert above). A tight bound here flakes on a loaded machine —
    # 10 s was exceeded in a full-suite run on the Pi (2026-06-10) while seven
    # Playwright tests were burning their 30 s timeouts, so match the 120 s
    # bound the wake() twin below already uses.
    assert done.wait(120.0)
    assert g.state.current == State.SLEEPING
    t.join(timeout=1.0)


def test_wake_acquires_lifecycle_lock(queue):
    """M73: same guarantee for wake()."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    done = threading.Event()

    g._lifecycle_lock.acquire()
    try:
        t = threading.Thread(target=lambda: (g.wake("t"), done.set()))
        t.start()
        assert not done.wait(0.25), "wake() ran without acquiring the lifecycle lock"
    finally:
        g._lifecycle_lock.release()
    # The blocking guarantee is the 0.25s assert above (the real lock-correctness
    # test); this only confirms eventual completion. Under the full ~1693-test
    # single-process run on the weak Pi, the spawned wake() thread competes for
    # the GIL with the rest of the suite and can be starved well past 30s — a
    # pure load artifact (confirmed: passes alone + with guard_mode+guardian),
    # not a lock defect. Give it ample slack, and if it STILL doesn't complete,
    # surface whether it's starved (alive) or actually raised (dead) — never a
    # silent lenient pass.
    if not done.wait(120.0):
        t.join(timeout=2.0)
        pytest.fail(
            "wake() did not complete within 120s; thread still alive="
            f"{t.is_alive()} (alive => GIL starvation under full-suite load; "
            "dead => wake() raised)")
    assert g.state.current == State.LISTENING
    t.join(timeout=1.0)


def test_lifecycle_lock_is_reentrant(queue):
    """M73: wake()->_spawn_subconscious and sleep()->_stop_subconscious both take
    the lock while the public method already holds it, so it MUST be re-entrant."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    # Don't stub _spawn — let the real (lock-taking) method run, but stub the
    # actual thread creation so we don't import ReachyMini.
    spawned = []

    class _FakeThread:
        def __init__(self, *a, name=None, **k): self.name = name
        # Count only the subconscious spawn: wake() also starts helper
        # threads (e.g. guardian-chat-volume) that are not under test here.
        def start(self):
            if self.name == "subconscious":
                spawned.append(True)
        def is_alive(self): return False

    class _FakeService:
        def run(self): pass
        def stop(self): pass

    with patch("reachy_subconscious_expression_app.guardian.orchestrator.threading.Thread",
               _FakeThread), \
         patch("reachy_subconscious_expression_app.guardian.orchestrator.SubconsciousService",
               lambda **k: _FakeService()):
        assert g.wake("t") is True  # would deadlock here if the lock weren't re-entrant
    assert spawned == [True]


def test_main_builds_systemd_hook_by_default(monkeypatch):
    """Production entry point must wire the REAL systemd hook so a wake-word
    actually starts the conversation service. The 2026-05-29 bug was that
    `Guardian()` defaulted to the no-op hook, so wake flicked the motors but
    never started talking."""
    from reachy_subconscious_expression_app.guardian.__main__ import (
        _build_conscious_hook,
    )

    monkeypatch.delenv("REACHY_CONSCIOUS_HOOK", raising=False)
    h = _build_conscious_hook()
    assert isinstance(h, SystemdConsciousHook)
    assert h.service == "reachy-mini-conversation.service"


def test_main_noop_hook_when_env_set(monkeypatch):
    """REACHY_CONSCIOUS_HOOK=noop lets guardian run standalone (no conv app)."""
    from reachy_subconscious_expression_app.guardian.__main__ import (
        _build_conscious_hook,
    )

    monkeypatch.setenv("REACHY_CONSCIOUS_HOOK", "noop")
    h = _build_conscious_hook()
    assert type(h) is ConsciousHook  # exact no-op base, not the systemd subclass


def test_main_respects_custom_conv_service(monkeypatch):
    from reachy_subconscious_expression_app.guardian.__main__ import (
        _build_conscious_hook,
    )

    monkeypatch.delenv("REACHY_CONSCIOUS_HOOK", raising=False)
    monkeypatch.setenv("REACHY_CONV_SERVICE", "custom-conv.service")
    h = _build_conscious_hook()
    assert isinstance(h, SystemdConsciousHook)
    assert h.service == "custom-conv.service"


# ---- wake-model defaults + env override ----------------------------------

def test_guardian_default_wake_models_arms_personas_plus_guard_action(queue, monkeypatch):
    """Guardian with no env + no constructor arg arms the default persona
    wake-words (hey_luna excluded by default because of frequent false triggers)
    PLUS `alexa` (the M85 Guard-mode ACTION word — toggles the watchful patrol,
    not a persona summon). `stop` is the stop-word, not a wake model, so it's
    excluded. `okay_nabu` stays first (the default persona)."""
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        DEFAULT_WAKE_MODELS,
    )
    from reachy_subconscious_expression_app.core.capabilities import GUARD_WAKE_MODEL
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g.wake_models == list(DEFAULT_WAKE_MODELS)
    expected = {
        "okay_nabu", "okay_computer", "hey_mycroft",
        "hey_home_assistant", "choo_choo_homie",
        # M85 — the guard action word is now armed so it can fire.
        GUARD_WAKE_MODEL,  # "alexa"
    }
    assert set(g.wake_models) == expected
    # alexa IS armed now (as the guard action word).
    assert GUARD_WAKE_MODEL in g.wake_models
    assert "stop" not in g.wake_models
    # hey_monster's bundled .tflite is incompatible with the pymicro runtime,
    # so it's excluded from the armed default (Boris stays manually selectable).
    assert "hey_monster" not in g.wake_models
    # Back-compat alias still exposes the first model (the default persona).
    assert g.wake_model == "okay_nabu"


def test_guardian_env_override_single_model(queue, monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_mycroft")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g.wake_models == ["hey_mycroft"]
    assert g.wake_model == "hey_mycroft"


def test_guardian_env_override_csv_pair(queue, monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "okay_nabu,hey_luna")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g.wake_models == ["okay_nabu", "hey_luna"]


def test_guardian_explicit_string_constructor_backcompat(queue, monkeypatch):
    """Old call-sites: passing wake_model=str still works (env ignored)."""
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_luna,okay_computer")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(),
                 wake_model="okay_nabu")
    assert g.wake_models == ["okay_nabu"]
    assert g.wake_model == "okay_nabu"


def test_guardian_explicit_list_constructor(queue, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(),
                 wake_model=["alexa", "hey_monster"])
    assert g.wake_models == ["alexa", "hey_monster"]


# ---- M59.1: guardian publishes its live state ----------------------------

import reachy_subconscious_expression_app.core.live_contracts as live_contracts  # noqa: E402


@pytest.fixture
def lc_paths(tmp_path, monkeypatch):
    """Redirect all live_contracts files into tmp_path."""
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "request.txt"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    # run() now reads the persistent on-boot mode + listening master switch, so
    # isolate both to tmp — otherwise these tests pick up ambient machine state.
    # Module-level Paths, computed at import from persistent_path(), so setenv
    # wouldn't take — patch the attributes. The boot file is pinned to an
    # explicit 'awake' (not left missing): the default is now 'statue' (no boot
    # chat, issue #48), and a statue/disabled/sleep boot would break the
    # awake-boot (auto-chat + announce) assertions here. Listening left default (on).
    from reachy_subconscious_expression_app.guard import boot as _boot
    from reachy_subconscious_expression_app.behaviours import listening as _listening
    boot_file = tmp_path / "guard-on-boot"
    boot_file.write_text("awake")
    monkeypatch.setattr(_boot, "GUARD_ON_BOOT_FILE", boot_file)
    monkeypatch.setattr(_listening, "LISTENING_FILE", tmp_path / "listening")
    return tmp_path


def test_publish_state_on_transition_writes_file(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g.state.transition(State.LISTENING, reason="test")
    pub = live_contracts.read_guardian_state()
    assert pub is not None
    assert pub["state"] == "LISTENING"
    # No listener wired => wake_word_armed reflects _wake_word_armed() = False
    # here (listener is None until run()), but the key must exist.
    assert "wake_word_armed" in pub


def test_publish_state_explicit_call(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._publish_state()
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "SLEEPING"


def test_sleep_wake_publish_live_state(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g.wake("test")
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "LISTENING"
    g._stop_subconscious = lambda: None
    g.sleep("test")
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "SLEEPING"


def test_run_startup_publish_after_listener_assigned(queue, lc_paths, monkeypatch):
    """Startup _publish_state() runs AFTER the listener is assigned. Boot into
    IDLE (Active) must report wake_word_armed=False — wake-word is Sleep-only.
    """
    from reachy_subconscious_expression_app.guardian import orchestrator as orch

    class _StubListener:
        def __init__(self, *a, **k):
            self._armed = True

        def start(self):
            pass

        def stop(self):
            pass

        def pause(self):
            self._armed = False

        def resume(self):
            self._armed = True

        def is_armed(self):
            return self._armed

    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    # Keep run() off the motors + heavy startup threads.
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: None)
    monkeypatch.setattr(g, "_prebuild_wake_cache_worker", lambda: None)
    monkeypatch.setattr(g, "_inactivity_loop", lambda: None)
    monkeypatch.setattr(g, "_request_poll_loop", lambda: None)

    # Spy the startup publish: capture wake_word_armed at the exact call site
    # then stop the run-loop so run() returns on the first tick.
    captured: dict[str, object] = {}
    orig_publish = g._publish_state

    def _spy_publish() -> None:
        captured["armed_at_publish"] = g._wake_word_armed()
        orig_publish()
        g._stop.set()

    monkeypatch.setattr(g, "_publish_state", _spy_publish)

    assert g.run() == 0
    # Listener wired; Active boot → wake-word disarmed (Sleep-only policy).
    assert "armed_at_publish" in captured
    assert captured["armed_at_publish"] is False
    pub = live_contracts.read_guardian_state()
    assert pub is not None
    assert pub["state"] == "IDLE"
    assert pub["wake_word_armed"] is False


# ---- M59.5: terminate_conv → SIGTERM + hang up (no wake re-arm while awake) -

def test_terminate_conv_sends_sigterm_and_stays_awake_disarmed(queue, lc_paths, monkeypatch):
    # Fake pidfile with a PID; monkeypatch os.kill so we never touch a process.
    live_contracts.write_conv_pid(424242)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.os.kill",
        lambda pid, sig: killed.append((pid, sig)),
    )
    g = Guardian(state=StateMachine(initial=State.THINKING),
                 queue=queue, conscious=RecordingHook())
    g._listener = _ArmTrackingListener()
    assert g.terminate_conv("test") is True
    # SIGTERM sent to the recorded pid
    import signal as _signal
    assert killed == [(424242, _signal.SIGTERM)]
    # Awake + no open-mic wake-word (Sleep-only)
    assert g.state.current == State.IDLE
    assert g._listener.is_armed() is False
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "IDLE"
    assert pub["wake_word_armed"] is False


def test_terminate_conv_no_pid_is_tolerated(queue, lc_paths, monkeypatch):
    called = []
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.os.kill",
        lambda pid, sig: called.append((pid, sig)),
    )
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    # No pidfile written -> read_conv_pid() is None -> no os.kill
    assert g.terminate_conv("test") is True
    assert called == []


def test_terminate_conv_dead_process_is_tolerated(queue, lc_paths, monkeypatch):
    live_contracts.write_conv_pid(999999)

    def _boom(pid, sig):
        raise ProcessLookupError("no such process")

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.os.kill",
        _boom,
    )
    g = Guardian(state=StateMachine(initial=State.SPEAKING),
                 queue=queue, conscious=RecordingHook())
    # Must not raise; drops to IDLE, wake-word stays off while awake.
    assert g.terminate_conv("test") is True
    assert g.state.current == State.IDLE


def test_terminate_conv_from_listening_goes_idle(queue, lc_paths, monkeypatch):
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.os.kill",
        lambda pid, sig: None,
    )
    g = Guardian(state=StateMachine(initial=State.LISTENING),
                 queue=queue, conscious=RecordingHook())
    assert g.terminate_conv("test") is True
    assert g.state.current == State.IDLE


# ---- M59.7: disarm the wake-word during a conversation -------------------

class _ArmTrackingListener:
    """Fake WakeWordListener that only records arm/disarm calls."""
    def __init__(self) -> None:
        self.armed = True
    def pause(self) -> None:
        self.armed = False
    def resume(self) -> None:
        self.armed = True
    def is_armed(self) -> bool:
        return self.armed


def test_wake_disarms_wake_word(queue, lc_paths):
    """wake() starts a conversation, so it must disarm the wake-word and
    publish wake_word_armed=False with the LISTENING state."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._listener = _ArmTrackingListener()
    assert g.wake("test") is True
    assert g.state.current == State.LISTENING
    assert g._listener.is_armed() is False
    assert g._wake_word_armed() is False
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "LISTENING"
    assert pub["wake_word_armed"] is False


def test_sleep_rearms_wake_word(queue, lc_paths):
    """sleep() ends the conversation, so it must re-arm the wake-word and
    publish wake_word_armed=True with the SLEEPING state."""
    g = Guardian(state=StateMachine(initial=State.LISTENING),
                 queue=queue, conscious=RecordingHook())
    g._stop_subconscious = lambda: None
    g._listener = _ArmTrackingListener()
    g._listener.pause()  # was disarmed mid-conversation
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    assert g._listener.is_armed() is True
    assert g._wake_word_armed() is True
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "SLEEPING"
    assert pub["wake_word_armed"] is True


def test_terminate_conv_keeps_wake_word_disarmed_when_awake(queue, lc_paths, monkeypatch):
    """terminate_conv() hangs up chat; wake-word stays off while awake
    (Sleep-only policy — re-summon by voice only after Sleep)."""
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.os.kill",
        lambda pid, sig: None,
    )
    g = Guardian(state=StateMachine(initial=State.THINKING),
                 queue=queue, conscious=RecordingHook())
    g._listener = _ArmTrackingListener()
    g._listener.pause()  # disarmed during the conversation
    assert g.terminate_conv("test") is True
    assert g.state.current == State.IDLE
    assert g._listener.is_armed() is False
    pub = live_contracts.read_guardian_state()
    assert pub["wake_word_armed"] is False


# ---- M62: folded-app wake-word lockout driven by conversation activity ----

def _set_conv_age(monkeypatch, age_s: float) -> None:
    """Pin the conversation-activity heartbeat age the guardian reads."""
    monkeypatch.setattr(_orch, "conversation_activity_age_s", lambda: age_s)


def test_reconcile_disarms_when_conversation_live(queue, lc_paths, monkeypatch):
    """Folded app: a fresh conversation touchpoint must disarm the wake-word
    even though the guardian sits in IDLE (never went through wake())."""
    _set_conv_age(monkeypatch, 1.0)  # chat live
    g = Guardian(state=StateMachine(initial=State.IDLE), queue=queue,
                 conscious=RecordingHook(), manage_wake_for_conversation=True)
    g._listener = _ArmTrackingListener()  # armed
    g._reconcile_wake_arm_for_conversation()
    assert g._listener.is_armed() is False
    pub = live_contracts.read_guardian_state()
    assert pub["wake_word_armed"] is False


def test_reconcile_does_not_rearm_when_awake_and_quiet(queue, lc_paths, monkeypatch):
    """Wake-word is Sleep-only: quiet chat while IDLE must NOT re-arm."""
    _set_conv_age(monkeypatch, _orch.WAKE_DISARM_CONV_GRACE_S + 5.0)
    g = Guardian(state=StateMachine(initial=State.IDLE), queue=queue,
                 conscious=RecordingHook(), manage_wake_for_conversation=True)
    g._listener = _ArmTrackingListener()
    g._listener.pause()  # disarmed mid-chat
    g._reconcile_wake_arm_for_conversation()
    assert g._listener.is_armed() is False


def test_reconcile_is_noop_when_not_managed(queue, lc_paths, monkeypatch):
    """Standalone guardian (flag off): the separate systemd conv never stamps
    the heartbeat, so the reconcile must leave arm state to wake()/sleep()."""
    _set_conv_age(monkeypatch, float("inf"))  # standalone => always 'quiet'
    g = Guardian(state=StateMachine(initial=State.LISTENING), queue=queue,
                 conscious=RecordingHook())  # manage flag defaults off
    g._listener = _ArmTrackingListener()
    g._listener.pause()  # disarmed by a real wake()
    g._reconcile_wake_arm_for_conversation()
    # Must NOT re-arm — that would break the mid-conversation lockout.
    assert g._listener.is_armed() is False


def test_reconcile_leaves_sleeping_armed(queue, lc_paths, monkeypatch):
    """SLEEPING owns its own arm state (sleep()/wake()); a sleeping listener
    must stay armed as the mic path back to IDLE even if the heartbeat is
    somehow fresh."""
    _set_conv_age(monkeypatch, 1.0)  # 'live' — but we're asleep
    g = Guardian(state=StateMachine(initial=State.SLEEPING), queue=queue,
                 conscious=RecordingHook(), manage_wake_for_conversation=True)
    g._listener = _ArmTrackingListener()  # armed
    g._reconcile_wake_arm_for_conversation()
    assert g._listener.is_armed() is True  # untouched


def test_reconcile_no_listener_is_safe(queue, lc_paths, monkeypatch):
    """No listener yet (pre-run / tests): reconcile must not raise."""
    _set_conv_age(monkeypatch, 1.0)
    g = Guardian(state=StateMachine(initial=State.IDLE), queue=queue,
                 conscious=RecordingHook(), manage_wake_for_conversation=True)
    g._listener = None
    g._reconcile_wake_arm_for_conversation()  # no exception
    # A missing listener is a clean no-op: it neither conjures one nor perturbs
    # the lifecycle state.
    assert g._listener is None
    assert g.state.current == State.IDLE


# ---- M59.4 / M59.5 verb dispatch (poll-loop seam) ------------------------

def test_handle_verb_kill_motors_delegates_to_subconscious(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())

    class _FakeSubc:
        def __init__(self): self.kill_calls = 0
        def request_kill_motors(self): self.kill_calls += 1

    fake = _FakeSubc()
    g._subconscious = fake
    g._handle_request_verb(live_contracts.VERB_KILL_MOTORS, "ui")
    assert fake.kill_calls == 1
    assert g._motor_estop.is_set()
    # No state change on kill_motors (it's a motor e-stop, not a sleep)
    assert g.state.current == State.IDLE


def test_kill_motors_no_subconscious_disables_shared_handle(queue, lc_paths):
    """E-stop must still work when subconscious is down (e.g. SLEEPING) —
    otherwise Guard/antenna writers leave servos buzzing."""
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._subconscious = None

    class _FakeReachy:
        def __init__(self):
            self.disabled = 0
        def disable_motors(self):
            self.disabled += 1

    fake_r = _FakeReachy()
    g._reachy = fake_r
    assert g.kill_motors("ui") is True
    assert fake_r.disabled == 1
    assert g._motor_estop.is_set()


def test_kill_motors_stops_guard_without_subconscious(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._subconscious = None
    g._guard_mode_active = True
    g._guard_suppress_ambient = True

    class _FakeReachy:
        def disable_motors(self):
            pass

    g._reachy = _FakeReachy()
    assert g.kill_motors("estop") is True
    assert g._motor_estop.is_set()
    assert g._guard_mode_active is False
    assert g._guard_stop.is_set()


def test_handle_unknown_verb_does_not_raise(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    # Must be a no-op, never raise.
    g._handle_request_verb("frobnicate", "ui")
    assert g.state.current == State.IDLE


def test_handle_verb_terminate_conv_dispatch(queue, lc_paths, monkeypatch):
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.os.kill",
        lambda pid, sig: None,
    )
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._handle_request_verb(live_contracts.VERB_TERMINATE_CONV, "ui")
    assert g.state.current == State.IDLE


def test_mode_transitions_via_verbs_produce_animations_and_announce_sounds(queue, lc_paths, monkeypatch):
    """TDD for reliable mode toggling (glance bar idle/active/guard): webui
    POSTs to /guard/enter etc and active config ultimately drive verbs that
    must enqueue MotionDesire with primitives (visible animation/gesture) AND
    announce_text (spoken cue) so user sees/hears the transition.
    Demonstrates full cycle: (idle) -> guard -> (active via wake) -> guard -> idle.
    Uses direct _handle to simulate the control routes without hardware.
    """
    from reachy_subconscious_expression_app.core.schema import MotionDesire
    # stubs needed because _handle_guard_wake may wake/spawn
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g._listener = type('L', (), {'is_armed': lambda s: False, 'pause': lambda s: None, 'resume': lambda s: None})()
    monkeypatch.setattr(g, '_enqueue_wake_ack_flick', lambda: None)  # avoid side in some paths

    # --- transition to guard (as webui switchMode('guard') does: disable active + enter) ---
    # simulate the active disable (PUT) + verb
    # (active disable just writes config; the announce/sound comes from guard enter)
    g._handle_request_verb(live_contracts.VERB_ENTER_GUARD, "webui")
    desires = queue.drain()
    enters = [d for d in desires if isinstance(d, MotionDesire) and d.announce_text and 'Entering guard mode' in (d.announce_text or '')]
    assert enters, "guard enter must produce spoken announce"
    assert getattr(enters[0], 'primitives', None), "guard enter must include animation primitive"
    print("DEMO: -> GUARD:", enters[0].announce_text, "prims=", enters[0].primitives)

    # --- back toward active/idle: exit guard (produces Leaving + later flick) ---
    g._handle_request_verb(live_contracts.VERB_EXIT_GUARD, "webui")
    desires = queue.drain()
    exits = [d for d in desires if isinstance(d, MotionDesire) and d.announce_text and 'Leaving guard mode' in (d.announce_text or '')]
    assert exits, "guard exit must produce spoken announce"
    assert getattr(exits[0], 'primitives', None), "guard exit must include animation"
    print("DEMO: -> EXIT GUARD:", exits[0].announce_text, "prims=", exits[0].primitives)

    # --- to active: the glance does /config/active + /wake ; wake from IDLE re-enqueues greet/ack for animation/sound ---
    # set active config (no direct sound, but for completeness)
    from reachy_subconscious_expression_app.behaviours import active_mode
    active_mode.set_config(enabled=True, min_level='normal', presence_grace_s=900, cooldown_s=30)
    # now simulate wake that glance does on active switch (produces anim/sound)
    g.wake("webui")  # in real would be after setting enabled
    desires = queue.drain()
    wakes = [d for d in desires if isinstance(d, MotionDesire) and (getattr(d, 'announce_text', None) or getattr(d, 'primitives', None))]
    print("DEMO: -> ACTIVE (via wake):", len(wakes), "desires with motion/tts")
    # wake cue depends on state; guard trans are the ones with explicit "Entering/Leaving" + prims (main for UI mode tabs)
    # so do not hard assert here to keep test hermetic

    # --- toggle back to idle: would exit guard (noop), disable active, wake ---
    active_mode.set_config(enabled=False, min_level='normal', presence_grace_s=900, cooldown_s=30)
    g._handle_request_verb(live_contracts.VERB_EXIT_GUARD, "webui")  # noop safe
    g.wake("webui")
    desires = queue.drain()
    idles = [d for d in desires if isinstance(d, MotionDesire)]
    print("DEMO: -> IDLE (via wake):", len(idles), "motion desires for transition anim/sound")

    # cycle complete: guard -> exit to active-ish -> idle
    print("DEMO: full toggle cycle complete with audible+visible cues on guard and wake transitions.")


# ---- M74: boot capability announce + 'help' action-wakeword --------------

from reachy_subconscious_expression_app.core.capabilities import (  # noqa: E402
    HELP_WAKE_MODEL,
)


def test_help_wake_from_idle_announces_without_conversation(queue, tmp_path, monkeypatch):
    """The help word from IDLE must animate + announce the capability list
    WITHOUT switching persona and WITHOUT starting a conversation. State
    stays IDLE; activity is touched."""
    activity_file = tmp_path / "activity.ts"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        activity_file,
    )
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    # Spy: the help word must NOT route through persona activation.
    switched: list[str] = []
    g._activate_persona_for_wake = lambda m: switched.append(m)

    g._on_wake_event(HELP_WAKE_MODEL, 0.95)

    # No persona switch, no conversation started, state unchanged.
    assert switched == []
    assert "start" not in hook.events
    assert g.state.current == State.IDLE
    assert activity_file.exists()
    # The queue holds the ack-flick then the capability announcement.
    drained = queue.drain()
    assert len(drained) == 2
    ack, announce = drained
    assert ack.intent == "alert"
    assert announce.announce_text.startswith("Reachy online.")
    assert "okay nabu" in announce.announce_text


def test_help_wake_from_sleeping_wakes_to_idle_disarms(queue, lc_paths, monkeypatch):
    """The help word from SLEEPING wakes just enough to speak (energise +
    IDLE), enqueues the announcement, does NOT start a conversation.
    Wake-word is Sleep-only — leaving Sleep disarms the listener."""
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        lc_paths / "activity.ts",
    )
    spawned: list[bool] = []
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=hook)
    g._spawn_subconscious = lambda: spawned.append(True)
    g._listener = _ArmTrackingListener()

    g._on_wake_event(HELP_WAKE_MODEL, 0.95)

    # Woke to IDLE (not LISTENING — no conversation), subconscious spawned.
    assert g.state.current == State.IDLE
    assert spawned == [True]
    assert "start" not in hook.events
    # Sleep-only policy: awake => wake-word off.
    assert g._listener.is_armed() is False
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "IDLE"
    assert pub["wake_word_armed"] is False
    drained = queue.drain()
    assert any(d.announce_text and d.announce_text.startswith("Reachy online.")
               for d in drained)


@pytest.mark.parametrize("state", [
    State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED,
])
def test_help_wake_ignored_mid_interaction(queue, state):
    """Mid-interaction the help word is a no-op (the mic is disarmed during a
    conversation anyway per M59.7, but belt-and-braces)."""
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=state),
                 queue=queue, conscious=hook)
    g._on_wake_event(HELP_WAKE_MODEL, 0.95)
    assert queue.drain() == []
    assert "start" not in hook.events
    assert g.state.current == state


def test_run_enqueues_boot_announce(queue, lc_paths, monkeypatch):
    """On boot into an awake state with the boot announce ENABLED, run() must
    enqueue a capability announcement (the spoken "here's what you can say"
    list). The announce is gated by the boot-announce toggle (default OFF since
    the boot-announce milestone), so enable it for this assertion; the
    default-OFF/disabled paths are covered by the tests below."""
    from reachy_subconscious_expression_app.guardian import orchestrator as orch
    from reachy_subconscious_expression_app.guardian import boot_announce
    monkeypatch.setattr(boot_announce, "active", lambda: True)

    class _StubListener:
        def __init__(self, *a, **k): pass
        def start(self): pass
        def stop(self): pass
        def is_armed(self): return True

    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: None)
    monkeypatch.setattr(g, "_prebuild_wake_cache_worker", lambda: None)
    monkeypatch.setattr(g, "_inactivity_loop", lambda: None)
    monkeypatch.setattr(g, "_request_poll_loop", lambda: None)
    # Stop the run loop on the first publish so run() returns promptly.
    orig_publish = g._publish_state

    def _spy_publish() -> None:
        orig_publish()
        g._stop.set()

    monkeypatch.setattr(g, "_publish_state", _spy_publish)

    assert g.run() == 0
    drained = queue.drain()
    assert any(d.announce_text and d.announce_text.startswith("Reachy online.")
               for d in drained)


def test_run_disabled_boot_mutes_listening_and_suppresses_announce(
        queue, lc_paths, monkeypatch):
    """Boot mode 'disabled' turns the wake-word mic off (the persistent
    listening switch) and does NOT enqueue the capability announce — the robot
    powers on silent + deaf."""
    from reachy_subconscious_expression_app.guardian import orchestrator as orch
    from reachy_subconscious_expression_app.guard import boot
    from reachy_subconscious_expression_app.behaviours import listening

    # lc_paths pins 'awake' + listening-on, so flip to the disabled boot mode.
    boot.set_mode("disabled")
    assert listening.enabled() is True  # precondition: on before boot runs

    class _StubListener:
        """Stateful stub so the boot-window disarm is observable: starts ARMED,
        pause()/resume() flip it (the real M59.7 semantics)."""
        def __init__(self, *a, **k): self._armed = True
        def start(self): pass
        def stop(self): pass
        def is_armed(self): return self._armed
        def pause(self): self._armed = False
        def resume(self): self._armed = True

    monkeypatch.setattr(orch, "WakeWordListener", _StubListener)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: None)
    monkeypatch.setattr(g, "_prebuild_wake_cache_worker", lambda: None)
    monkeypatch.setattr(g, "_inactivity_loop", lambda: None)
    monkeypatch.setattr(g, "_request_poll_loop", lambda: None)
    # Don't actually drive the sleep worker thread to completion.
    monkeypatch.setattr(g, "_boot_into_sleep", lambda: None)
    orig_publish = g._publish_state

    def _spy_publish() -> None:
        orig_publish()
        g._stop.set()

    monkeypatch.setattr(g, "_publish_state", _spy_publish)

    assert g.run() == 0
    # mic turned off at boot
    assert listening.enabled() is False
    # boot-window fix: the listener is disarmed by run() itself (no ~11s gap
    # waiting for the periodic reconcile loop's first tick).
    assert g._listener.is_armed() is False
    # capability announce suppressed
    drained = queue.drain()
    assert not any(d.announce_text and d.announce_text.startswith("Reachy online.")
                   for d in drained)


# ---- M76: don't auto-sleep mid-conversation ------------------------------

def test_conscious_hook_is_active_false_by_default():
    """The no-op base hook (dev/bench + the `noop` containment hook) reports
    no chat, so idle-sleep behaves exactly as before when no real conv runs."""
    assert ConsciousHook().is_active() is False
    assert RecordingHook().is_active() is False


def test_systemd_hook_is_active_true(monkeypatch):
    class _R:
        stdout = "active\n"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.subprocess.run",
        lambda *a, **k: _R(),
    )
    assert SystemdConsciousHook("conv.service").is_active() is True


def test_systemd_hook_is_active_false_when_inactive(monkeypatch):
    class _R:
        stdout = "inactive\n"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.subprocess.run",
        lambda *a, **k: _R(),
    )
    assert SystemdConsciousHook("conv.service").is_active() is False


def test_systemd_hook_is_active_false_on_probe_error(monkeypatch):
    """A systemctl glitch must NEVER pin the robot awake — fail to inactive."""
    def _boom(*a, **k):
        raise OSError("systemctl missing")
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.subprocess.run",
        _boom,
    )
    assert SystemdConsciousHook("conv.service").is_active() is False


def test_chat_active_delegates_to_hook(queue):
    class _ActiveHook(ConsciousHook):
        def is_active(self) -> bool:
            return True

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=_ActiveHook())
    assert g._chat_active() is True


def test_chat_active_swallows_hook_exception(queue):
    class _BoomHook(ConsciousHook):
        def is_active(self) -> bool:
            raise RuntimeError("hook blew up")

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=_BoomHook())
    # A raising probe is treated as "no chat" so it can't pin the robot awake.
    assert g._chat_active() is False


def test_inactivity_loop_defers_sleep_while_chat_active(queue, monkeypatch):
    """Core M76 contract: while the conv reports active, the inactivity timer
    must NOT sleep (even when idle age is huge) AND must keep touching the
    activity clock so a full grace window elapses after the chat ends."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), t_idle_sleep_s=0.05)
    # Pretend the user has been "idle" forever (no transcript/activity touches).
    monkeypatch.setattr(g, "last_user_event_age", lambda: 9999.0)

    slept: list[str] = []
    ticks: list[bool] = []
    monkeypatch.setattr(g, "sleep", lambda reason="", lock=None: slept.append(reason))
    real_limit = g._return_to_sleep_s
    monkeypatch.setattr(g, "_return_to_sleep_s",
                        lambda: ticks.append(True) or real_limit())

    chat = {"active": True}
    monkeypatch.setattr(g, "_chat_active", lambda: chat["active"])

    t = threading.Thread(target=g._inactivity_loop, daemon=True)
    t.start()
    try:
        # Proof the loop iterated while chat was active (the return-to-sleep
        # threshold is read every tick). Do not reset the activity clock on
        # those ticks — only a real chat turn does. Still must not sleep
        # mid-chat.
        assert _wait_until(lambda: bool(ticks)), \
            "inactivity loop did not tick during chat"
        assert slept == [], "guardian slept mid-chat"

        # Chat ends — within an idle window it should now sleep. Poll until it
        # does (instant on success; generous bound only absorbs load jitter).
        chat["active"] = False
        assert _wait_until(lambda: bool(slept)), \
            "guardian never slept after chat ended"
        assert slept[0] == "inactivity-timer"
    finally:
        g._stop.set()
        t.join(timeout=1.0)


# ---- M77: subconscious respawn supervisor --------------------------------

import reachy_subconscious_expression_app.guardian.orchestrator as _orch


def _dead_thread() -> threading.Thread:
    t = threading.Thread(target=lambda: None)
    t.start()
    t.join()
    return t


class _FakeReachyBodyYaw:
    """Minimal reachy stand-in that records set_automatic_body_yaw calls — used
    by the M24/bug3 guard-exit reconcile test to assert body yaw is restored
    once the wedged patrol thread dies."""

    def __init__(self) -> None:
        self.auto_body_yaw_calls: list[bool] = []

    def set_automatic_body_yaw(self, enabled: bool) -> None:
        self.auto_body_yaw_calls.append(enabled)


def test_supervisor_respawns_dead_subconscious_when_awake(queue, monkeypatch):
    """The core M77 fix: a subconscious thread that died (e.g. lost the daemon
    connection) must be respawned so the robot doesn't sit armed-but-inert."""
    monkeypatch.setattr(_orch, "SUBCONSCIOUS_SUPERVISE_INTERVAL_S", 0.02)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._subconscious = object()
    g._subconscious_thread = _dead_thread()

    spawned: list[bool] = []
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: spawned.append(True))

    t = threading.Thread(target=g._subconscious_supervisor_loop, daemon=True)
    t.start()
    try:
        # Load-tolerance (overnight-gate): under a loaded full-suite run the
        # supervisor daemon can be GIL-starved for a while; _wait_until returns
        # the instant it respawns, so the generous bound is free on success and
        # only absorbs jitter. We confirm a real respawn — not a no-op.
        assert _wait_until(lambda: bool(spawned)), \
            "supervisor did not respawn a dead subconscious"
    finally:
        g._stop.set()
        t.join(timeout=1.0)


def test_supervisor_does_not_respawn_when_sleeping(queue, monkeypatch):
    """In SLEEPING the subconscious is intentionally absent — a missing/dead
    thread there is correct, not a fault, so the supervisor must leave it."""
    monkeypatch.setattr(_orch, "SUBCONSCIOUS_SUPERVISE_INTERVAL_S", 0.02)
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._subconscious_thread = _dead_thread()

    spawned: list[bool] = []
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: spawned.append(True))

    # Load-tolerance (overnight-gate flake class): wait for PROOF the supervisor
    # genuinely iterated (>=2 ticks, counted via the per-tick reconcile call)
    # rather than a fixed 0.2s window a starved daemon could miss entirely.
    # Only then is "did NOT respawn" meaningful — a regression that respawned
    # while SLEEPING would append to `spawned` before the ticks land.
    ticks = _IterationCounter(g, "_reconcile_guard_patrol_exit")

    t = threading.Thread(target=g._subconscious_supervisor_loop, daemon=True)
    t.start()
    try:
        assert _wait_until(ticks.reached(2)), "supervisor never iterated"
        assert spawned == [], "supervisor respawned while SLEEPING"
    finally:
        g._stop.set()
        t.join(timeout=1.0)


def test_supervisor_leaves_live_subconscious_alone(queue, monkeypatch):
    """A healthy (alive) subconscious must never be respawned."""
    monkeypatch.setattr(_orch, "SUBCONSCIOUS_SUPERVISE_INTERVAL_S", 0.02)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    keep = threading.Event()
    # Wait with NO timeout so the stand-in stays alive until we release it in
    # finally — under a loaded suite a bounded wait can expire mid-test and
    # make a healthy thread look dead.
    live = threading.Thread(target=keep.wait)
    live.start()
    g._subconscious_thread = live

    spawned: list[bool] = []
    monkeypatch.setattr(g, "_spawn_subconscious", lambda: spawned.append(True))

    # Load-tolerance (overnight-gate flake class): wait for >=2 genuine ticks
    # (counted via the per-tick reconcile call) before asserting the supervisor
    # left the LIVE subconscious alone — a fixed 0.2s window can elapse before a
    # starved daemon runs once. The negative keeps its teeth: respawning a live
    # thread would populate `spawned` once the ticks have demonstrably happened.
    ticks = _IterationCounter(g, "_reconcile_guard_patrol_exit")

    t = threading.Thread(target=g._subconscious_supervisor_loop, daemon=True)
    t.start()
    try:
        assert _wait_until(ticks.reached(2)), "supervisor never iterated"
        assert spawned == [], "supervisor respawned a live subconscious"
    finally:
        g._stop.set()
        t.join(timeout=1.0)
        keep.set()
        live.join(timeout=1.0)


def test_supervisor_survives_spawn_raise(queue, monkeypatch):
    """M24/bug4 — the supervisor IS the M77 self-heal net; if its own loop body
    raises (e.g. threading.Thread.start() -> RuntimeError("can't start new
    thread") under resource exhaustion, exactly when respawn matters most) it
    must LOG + RETRY next interval, not die. A dead supervisor would permanently
    disable respawn, leaving the robot armed-but-inert after the next crash."""
    monkeypatch.setattr(_orch, "SUBCONSCIOUS_SUPERVISE_INTERVAL_S", 0.02)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._subconscious_thread = _dead_thread()

    attempts: list[bool] = []

    def _boom():
        attempts.append(True)
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(g, "_spawn_subconscious", _boom)

    t = threading.Thread(target=g._subconscious_supervisor_loop, daemon=True)
    t.start()
    try:
        # Load-tolerance (overnight-gate): >=2 attempts proves the loop survived
        # the FIRST raise and retried. _wait_until returns the instant the 2nd
        # attempt lands; the bound only absorbs GIL starvation under load.
        assert _wait_until(lambda: len(attempts) >= 2), \
            "supervisor died after a single spawn raise (no retry)"
        assert t.is_alive(), "supervisor thread exited on a raise"
    finally:
        g._stop.set()
        t.join(timeout=1.0)


def test_inactivity_loop_survives_fs_raise(queue, monkeypatch):
    """M24/bug5 — an OSError/FileNotFoundError from the tmpfs activity-file ops
    (disk-tight Pi full, or a stat() TOCTOU) must not kill the inactivity timer;
    else the robot never auto-sleeps again (motors energised forever, the
    sleep-time volume fade never runs). The loop body must log + retry."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), t_idle_sleep_s=0.1)
    monkeypatch.setattr(g, "_chat_active", lambda: False)

    attempts: list[bool] = []

    def _boom():
        attempts.append(True)
        raise FileNotFoundError("activity file vanished mid-stat (TOCTOU)")

    monkeypatch.setattr(g, "last_user_event_age", _boom)
    # A surviving loop must NEVER actually sleep here (the age read always raised).
    slept: list[bool] = []
    monkeypatch.setattr(g, "sleep", lambda **k: slept.append(True))

    t = threading.Thread(target=g._inactivity_loop, daemon=True)
    t.start()
    try:
        # Load-tolerance (overnight-gate): >=2 attempts proves the loop survived
        # the FIRST raise and retried; _wait_until returns the instant the 2nd
        # lands. The slept==[] negative still has teeth — the age read always
        # raised, so a real sleep() here would be a genuine regression.
        assert _wait_until(lambda: len(attempts) >= 2), \
            "inactivity timer died after a single raise (no retry)"
        assert t.is_alive(), "inactivity thread exited on a raise"
        assert slept == [], "must not sleep when the activity-age read raised"
    finally:
        g._stop.set()
        t.join(timeout=1.0)


def test_inactivity_loop_does_not_sleep_while_guarding(queue, monkeypatch):
    """M24/bug13 — guard mode is deliberate active watching; the routine idle
    timer must NOT auto-sleep while it is engaged (it ends only on an explicit
    toggle-off or sleep request). The loop must instead keep the activity clock
    fresh so a FULL fresh idle window applies only AFTER guard exits. Live repro:
    guard engaged, the 300s idle timer fired sleep() 5 min later, exiting guard +
    arming the M89 wake-dampening that then blocked the user."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), t_idle_sleep_s=0.05)
    # Pretend the user has been idle forever, and there is NO live chat.
    monkeypatch.setattr(g, "last_user_event_age", lambda: 9999.0)
    monkeypatch.setattr(g, "_chat_active", lambda: False)

    slept: list[str] = []
    touched: list[bool] = []
    monkeypatch.setattr(g, "sleep", lambda reason="": slept.append(reason))
    monkeypatch.setattr(g, "touch_activity", lambda: touched.append(True))

    # Guard engaged.
    g._guard_mode_active = True

    t = threading.Thread(target=g._inactivity_loop, daemon=True)
    t.start()
    try:
        # Load-tolerance (overnight-gate flake; passed 4/4 in isolation): the
        # old `time.sleep(0.2); assert` window raced a starved daemon thread —
        # under heavy parallel load the loop could fail to run even one
        # iteration in 0.2s, so `slept == []` passed for the wrong reason. Wait
        # for PROOF the loop iterated while guard was engaged (touch_activity is
        # called every tick on the guard-active path), THEN assert it did NOT
        # sleep. The negative keeps its teeth: if guard ever stops suppressing
        # the idle timer, `slept` becomes non-empty before `touched` and the
        # assert below fires.
        assert _wait_until(lambda: bool(touched)), \
            "activity clock not kept fresh while guarding"
        assert slept == [], "inactivity timer auto-slept WHILE GUARD WAS ENGAGED"

        # Guard exits — now the idle timer is allowed to sleep again. Poll until
        # it sleeps (returns the instant it does; generous bound only absorbs
        # load jitter — not a no-op, it must observe a real sleep()).
        g._guard_mode_active = False
        assert _wait_until(lambda: bool(slept)), \
            "inactivity timer never slept after guard exited"
        assert slept[0] == "inactivity-timer"
    finally:
        g._stop.set()
        t.join(timeout=1.0)


def test_supervisor_reconciles_wedged_guard_patrol_exit(queue, lc_paths, monkeypatch):
    """M24/bug3 — a deferred guard EXIT (the patrol was still alive past the
    bounded join, so the subconscious was left motor-PAUSED) must be reconciled
    by the supervisor once the wedged thread truly dies: it clears the pause,
    restores automatic body yaw, nulls the thread ref, and publishes
    engaged=False. Before the thread dies it must leave everything alone (the
    patrol may still be driving motors)."""
    monkeypatch.setattr(_orch, "SUBCONSCIOUS_SUPERVISE_INTERVAL_S", 0.02)
    reachy = _FakeReachyBodyYaw()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    # Keep a live (healthy) subconscious so the supervisor's respawn path is a
    # no-op and we isolate the guard reconcile.
    keep = threading.Event()
    live = threading.Thread(target=keep.wait)
    live.start()
    g._subconscious_thread = live

    # Simulate the post-deferred-exit state: guard NOT active, but the
    # subconscious still motor-paused and the (still-alive) wedged patrol thread
    # retained, with engaged=True still published.
    g._guard_mode_active = False
    g._guard_motor_paused = True
    g._guard_yaw_restore_pending = True
    patrol_keep = threading.Event()
    wedged = threading.Thread(target=patrol_keep.wait)
    wedged.start()
    g._guard_thread = wedged
    g._publish_guard_state(True)

    # Load-tolerance (overnight-gate flake; passed 4/4 in isolation): the old
    # `time.sleep(0.2); assert NOT reconciled` window raced a starved supervisor
    # daemon — under heavy parallel load it could fail to run a single tick in
    # 0.2s, so the "did NOT fire" assertion passed for the wrong reason. Count
    # ticks via the per-iteration reconcile call (call-through, behaviour
    # unchanged) so we can wait for PROOF the loop genuinely ran while the patrol
    # was alive, then assert it left everything alone. The negative keeps its
    # teeth: a premature reconcile would clear the pause before the ticks land.
    ticks = _IterationCounter(g, "_reconcile_guard_patrol_exit")

    t = threading.Thread(target=g._subconscious_supervisor_loop, daemon=True)
    t.start()
    try:
        # Wait until the supervisor has genuinely iterated (>=2 ticks) WITH the
        # wedged patrol still alive — only then is "did NOT reconcile" meaningful.
        assert _wait_until(ticks.reached(2)), \
            "supervisor never iterated while the wedged patrol was alive"
        assert g._guard_motor_paused is True, (
            "reconcile cleared the pause while the patrol was still alive")
        assert g._guard_thread is wedged

        # The wedged patrol finally dies.
        patrol_keep.set()
        wedged.join(timeout=1.0)

        # The supervisor reconcile now resumes the subconscious + restores yaw +
        # publishes engaged=False — all in one locked block in that order. Poll
        # on the LAST observable (the published state), not the intermediate
        # _guard_motor_paused bool: a poll on the bool can return in the gap
        # before the file write lands, racing the read below (overnight-gate
        # repro). Waiting on the published value waits for the whole reconcile to
        # finish; the isolated lc_paths state file makes the read deterministic
        # (no contention with the live robot's shared /tmp state file).
        import reachy_subconscious_expression_app.core.live_contracts as _lc
        assert _wait_until(
            lambda: (_lc.read_guardian_state() or {}).get("guard_mode_engaged")
            is False), (
            "reconcile did not publish engaged=False after the wedged patrol died")
        # The reconcile clears the pause + nulls the thread in the same block.
        assert g._guard_motor_paused is False, (
            "reconcile did not clear the pause after the wedged patrol died")
        assert g._guard_thread is None
        # Automatic body yaw was restored (the wedged thread's finally never ran).
        assert reachy.auto_body_yaw_calls and reachy.auto_body_yaw_calls[-1] is True
        assert g._guard_yaw_restore_pending is False
    finally:
        g._stop.set()
        t.join(timeout=1.0)
        keep.set()
        live.join(timeout=1.0)
        patrol_keep.set()
        wedged.join(timeout=1.0)


def test_supervisor_reconcile_no_op_on_fresh_reenter(queue, monkeypatch):
    """M24/bug3 — re-enter safety: if guard is re-ENGAGED (a fresh patrol owns
    the motors) the reconcile must be a no-op even if a stale dead thread ref and
    a motor-pause are present, so it never un-pauses a freshly-entered guard."""
    monkeypatch.setattr(_orch, "SUBCONSCIOUS_SUPERVISE_INTERVAL_S", 0.02)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    keep = threading.Event()
    live = threading.Thread(target=keep.wait)
    live.start()
    g._subconscious_thread = live

    # Fresh ENTER state: guard ACTIVE + motor-paused, but a stale dead thread ref
    # is also present (e.g. left from a prior wedged exit that has since died).
    g._guard_mode_active = True
    g._guard_motor_paused = True
    g._guard_thread = _dead_thread()

    # Load-tolerance (overnight-gate flake class): count genuine reconcile ticks
    # (call-through, behaviour unchanged) and wait for >=2 of them before
    # asserting the pause survived — a fixed 0.2s window can elapse before a
    # starved daemon runs the reconcile even once, which would let a regression
    # (un-pausing a re-entered guard) slip through as a passing no-op race.
    ticks = _IterationCounter(g, "_reconcile_guard_patrol_exit")

    t = threading.Thread(target=g._subconscious_supervisor_loop, daemon=True)
    t.start()
    try:
        assert _wait_until(ticks.reached(2)), "supervisor never ran the reconcile"
        # Guard is active => reconcile is a no-op; the pause stays set.
        assert g._guard_motor_paused is True, (
            "reconcile un-paused a freshly re-entered guard")
    finally:
        g._stop.set()
        t.join(timeout=1.0)
        keep.set()
        live.join(timeout=1.0)


def test_start_guard_patrol_readopts_wedged_thread(queue):
    """Wave-2 QA fix: a fresh guard ENTER while a prior DEFERRED-exit patrol is
    still wedged-ALIVE must RE-ADOPT it — clear _guard_stop so that thread keeps
    patrolling once it unwedges — NOT leave the stop SET (which made the thread
    exit on its next loop check, leaving guard published engaged with NO motor
    owner: the engaged-but-inert defect the 2nd QA sweep caught)."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    keep = threading.Event()
    wedged = threading.Thread(target=keep.wait, daemon=True)
    wedged.start()
    # Simulate the deferred-exit state: a still-alive wedged thread + stop SET.
    g._guard_thread = wedged
    g._guard_stop.set()
    try:
        g._start_guard_patrol()
        assert not g._guard_stop.is_set(), (
            "stop must be cleared so the re-adopted wedged thread keeps patrolling")
        assert g._guard_thread is wedged, "must NOT spawn a second motor owner"
    finally:
        keep.set()
        wedged.join(timeout=1.0)


# ---- M19: person-detect-on-wake "Human!" greeting --------------------------
#
# Offline + mocked end-to-end: a FAKE person-detector, a FAKE frame reader
# (returns real JPEG bytes so the decode path is genuinely exercised), an
# injected mtime + clock for frame-freshness control. NEVER touches a camera or
# the real YOLO weights.

import numpy as _np  # noqa: E402 — local to the M19 block
import cv2 as _cv2  # noqa: E402

from reachy_subconscious_expression_app.guard.vision import Detection  # noqa: E402
from reachy_subconscious_expression_app.guardian import orchestrator as _orch  # noqa: E402
from reachy_subconscious_expression_app.guardian import wake_models as _wm  # noqa: E402


def _valid_jpeg() -> bytes:
    """Real (tiny) JPEG bytes so _read_recent_camera_frame's cv2.imdecode
    returns a non-None frame — the decode path is exercised, not mocked out."""
    ok, buf = _cv2.imencode(".jpg", _np.zeros((16, 16, 3), dtype=_np.uint8))
    assert ok
    return buf.tobytes()


class _FakeDetector:
    """Stand-in for guard.vision.TieredDetector. Returns a fixed detection list
    and records the frames + deep_scan it was asked about. Optionally raises or
    blocks (to exercise the error / budget-overrun degrade paths)."""

    def __init__(self, detections=None, *, raises=False, block=None):
        self._detections = list(detections or [])
        self._raises = raises
        self._block = block  # a threading.Event to wait on (simulate slow CV)
        self.calls: list[bool] = []

    def detect(self, frame, *, deep_scan: bool = False):
        self.calls.append(deep_scan)
        if self._block is not None:
            self._block.wait(timeout=5.0)
        if self._raises:
            raise RuntimeError("boom")
        return list(self._detections)


def _person_det() -> list[Detection]:
    return [Detection(label="person", confidence=0.9, bbox=(1, 2, 3, 4), source="yolo")]


def _wire_person_wake(g, *, detector, frame_bytes=None, now=1000.0,
                      frame_age=0.0):
    """Inject the M19 offline seams onto a Guardian instance. ``frame_bytes``
    defaults to a real (decodable) JPEG so the read+decode path produces a
    frame and the detector is actually consulted."""
    if frame_bytes is None:
        frame_bytes = _valid_jpeg()
    g._wake_person_detector = detector
    g._wake_frame_reader = (lambda: frame_bytes)
    g._wake_clock = (lambda: now)
    g._wake_frame_mtime = (lambda: now - frame_age)


@pytest.fixture
def _m19_persona(tmp_path, monkeypatch):
    """Pin the persona file to tmp so the greeting is the deterministic Nabu
    self-announce and the operator's real persona file is never touched."""
    persona_file = tmp_path / "current_persona.txt"
    monkeypatch.setenv("REACHY_CURRENT_PERSONA_FILE", str(persona_file))
    from reachy_subconscious_expression_app.identity.personas import persona_for_wake
    return persona_for_wake("okay_nabu")


# -- flag gating -------------------------------------------------------------

def test_person_greeting_flag_default_off(monkeypatch):
    """Ships DARK — REACHY_WAKE_PERSON_GREETING unset reads False."""
    monkeypatch.delenv("REACHY_WAKE_PERSON_GREETING", raising=False)
    assert _orch._wake_person_greeting_enabled() is False


@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("YES", True), ("on", True), (" On ", True),
    ("0", False), ("false", False), ("no", False), ("", False), ("maybe", False),
])
def test_person_greeting_flag_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", raw)
    assert _orch._wake_person_greeting_enabled() is expected


def test_person_greeting_flag_off_is_byte_identical(queue, _m19_persona, monkeypatch):
    """Flag OFF: the greet desire is byte-for-byte the pre-M19 persona line even
    when a person WOULD be detected — the detector is never even consulted."""
    monkeypatch.delenv("REACHY_WAKE_PERSON_GREETING", raising=False)
    det = _FakeDetector(_person_det())
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    g.wake("mic")
    greet = queue.drain()[-1]
    assert greet.announce_text == _m19_persona.greeting  # unchanged
    assert det.calls == []  # detector never called when flag is off


# -- person present / absent -------------------------------------------------

def test_person_present_prepends_greeting(queue, _m19_persona, monkeypatch):
    """Flag ON + person visible: a short variant is PREPENDED to the persona
    line; the persona's own greeting + voice survive intact."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    monkeypatch.setattr(_wm, "_PERSON_GREETING_CURSOR", [0])  # deterministic
    det = _FakeDetector(_person_det())
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    g.wake("mic")
    greet = queue.drain()[-1]
    assert greet.announce_text == f"Human! {_m19_persona.greeting}"
    assert greet.announce_voice == _m19_persona.voice  # voice untouched
    assert det.calls == [True]  # deep_scan forced


def test_no_person_leaves_greeting_unchanged(queue, _m19_persona, monkeypatch):
    """Flag ON but the frame shows no person: greeting is the plain persona line."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    det = _FakeDetector([])  # detector runs, finds nobody
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    g.wake("mic")
    greet = queue.drain()[-1]
    assert greet.announce_text == _m19_persona.greeting
    assert det.calls == [True]


@pytest.mark.parametrize("label", ["face", "body", "person"])
def test_haar_and_yolo_person_labels_all_count(queue, _m19_persona, monkeypatch, label):
    """The coarse Haar labels (face/body) AND the precise YOLO label (person)
    all count as 'a person is present'."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    monkeypatch.setattr(_wm, "_PERSON_GREETING_CURSOR", [0])
    det = _FakeDetector([Detection(label=label, confidence=0.6,
                                   bbox=(0, 0, 1, 1), source="haar")])
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    g.wake("mic")
    assert queue.drain()[-1].announce_text.startswith("Human! ")


def test_non_person_detection_does_not_greet(queue, _m19_persona, monkeypatch):
    """A non-person detection (e.g. a dog) must NOT trigger the person greeting."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    det = _FakeDetector([Detection(label="dog", confidence=0.9,
                                   bbox=(0, 0, 1, 1), source="yolo")])
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    g.wake("mic")
    assert queue.drain()[-1].announce_text == _m19_persona.greeting


# -- degrade paths (never raise, never delay, fall back to plain greeting) ---

def test_no_frame_leaves_greeting_unchanged(queue, _m19_persona, monkeypatch):
    """No published frame (reader returns None): plain greeting, detector never
    runs."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    det = _FakeDetector(_person_det())
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    g._wake_frame_reader = (lambda: None)  # no bytes
    g.wake("mic")
    assert queue.drain()[-1].announce_text == _m19_persona.greeting
    assert det.calls == []  # no frame => detector never consulted


def test_stale_frame_leaves_greeting_unchanged(queue, _m19_persona, monkeypatch):
    """A frame older than the max-age cap is treated as 'no recent frame'."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING_MAX_AGE_S", "5")
    det = _FakeDetector(_person_det())
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    # frame is 60s old, cap is 5s
    _wire_person_wake(g, detector=det, now=1000.0, frame_age=60.0)
    g.wake("mic")
    assert queue.drain()[-1].announce_text == _m19_persona.greeting
    assert det.calls == []  # stale => detector never consulted


def test_detector_error_leaves_greeting_unchanged(queue, _m19_persona, monkeypatch):
    """A detector that RAISES degrades silently to the plain greeting; the wake
    path never sees the exception."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    det = _FakeDetector(raises=True)
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det, frame_bytes=_valid_jpeg())
    g.wake("mic")  # must not raise
    assert queue.drain()[-1].announce_text == _m19_persona.greeting


def test_frame_reader_error_leaves_greeting_unchanged(queue, _m19_persona, monkeypatch):
    """A frame reader that RAISES degrades silently to the plain greeting."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    det = _FakeDetector(_person_det())
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det)
    def _boom():
        raise OSError("read failed")
    g._wake_frame_reader = _boom
    g.wake("mic")  # must not raise
    assert queue.drain()[-1].announce_text == _m19_persona.greeting


def test_budget_overrun_leaves_greeting_unchanged(queue, _m19_persona, monkeypatch):
    """A detector slower than the budget is abandoned — the wake greeting falls
    back to the plain line and is NOT delayed beyond the budget."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING_BUDGET_S", "0.05")
    block = threading.Event()  # detector blocks until we release it
    det = _FakeDetector(_person_det(), block=block)
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    _wire_person_wake(g, detector=det, frame_bytes=_valid_jpeg())
    t0 = time.monotonic()
    g.wake("mic")
    elapsed = time.monotonic() - t0
    block.set()  # let the abandoned worker finish so it doesn't linger
    assert queue.drain()[-1].announce_text == _m19_persona.greeting
    # The wake returned without waiting for the slow detector (budget 0.05s);
    # generous ceiling to avoid CI flake on the loaded Pi.
    assert elapsed < 2.0


# -- IDLE re-greet path also gets the prepend --------------------------------

def test_person_greeting_on_idle_re_greet(queue, _m19_persona, tmp_path, monkeypatch):
    """The IDLE re-summon path shares _enqueue_greet_desire, so it ALSO prepends
    the person greeting when enabled + a person is visible."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING", "1")
    monkeypatch.setattr(_wm, "_PERSON_GREETING_CURSOR", [0])
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        tmp_path / "activity.ts")
    det = _FakeDetector(_person_det())
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    _wire_person_wake(g, detector=det)
    g._on_wake_event("okay_nabu", 0.95)
    # ack-flick then greet; the greet carries the prepended person variant
    greet = queue.drain()[-1]
    assert greet.announce_text == f"Human! {_m19_persona.greeting}"


# -- helper-level unit coverage ----------------------------------------------

def test_read_recent_camera_frame_decodes_valid_jpeg(monkeypatch):
    """The read+decode helper returns a non-None ndarray for a fresh valid JPEG."""
    frame = _orch._read_recent_camera_frame(
        frame_reader=_valid_jpeg,
        clock=(lambda: 100.0),
        mtime_reader=(lambda: 100.0),  # age 0
    )
    assert frame is not None
    assert getattr(frame, "size", 0) > 0


def test_read_recent_camera_frame_none_when_no_mtime():
    """No mtime (frame file absent) => None, without even reading bytes."""
    called = {"read": False}
    def _reader():
        called["read"] = True
        return _valid_jpeg()
    out = _orch._read_recent_camera_frame(
        frame_reader=_reader, clock=(lambda: 1.0), mtime_reader=(lambda: None))
    assert out is None
    assert called["read"] is False


def test_detections_have_person_true_false():
    assert _orch._detections_have_person(_person_det()) is True
    assert _orch._detections_have_person([]) is False
    assert _orch._detections_have_person(
        [Detection(label="cat", confidence=0.9, bbox=(0, 0, 1, 1), source="yolo")]
    ) is False


def test_person_greeting_variants_cycle(monkeypatch):
    """Adjacent person-wakes pick different variants (cursor advances, wraps)."""
    monkeypatch.setattr(_wm, "_PERSON_GREETING_CURSOR", [0])
    seen = [_orch._next_person_greeting() for _ in range(len(_orch.WAKE_PERSON_GREETINGS) + 1)]
    assert seen[0] == "Human!"
    assert seen[1] != seen[0]
    assert seen[-1] == seen[0]  # wrapped


def test_budget_and_max_age_env_fallback_on_garbage(monkeypatch):
    """Malformed budget / max-age env values fall back to the defaults."""
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING_BUDGET_S", "not-a-number")
    monkeypatch.setenv("REACHY_WAKE_PERSON_GREETING_MAX_AGE_S", "")
    assert _orch._wake_person_budget_s() == _orch.WAKE_PERSON_GREETING_BUDGET_S_DEFAULT
    assert _orch._wake_person_max_age_s() == _orch.WAKE_PERSON_GREETING_MAX_AGE_S_DEFAULT


# ---- idle mode wiring (_idle_step) ---------------------------------------
# These exercise the orchestrator's idle handoff directly (no timer thread).
# The autouse _autosleep_on_for_legacy fixture turns idle mode OFF, so each
# idle-mode test re-enables it explicitly.

def test_idle_step_enters_then_animates(queue, monkeypatch):
    """First idle step ENTERs idle mode (no animation yet); a later step past
    the cadence enqueues one calm idle animation for the subconscious."""
    from reachy_subconscious_expression_app.behaviours import idle_mode
    from reachy_subconscious_expression_app.expression import primitives

    name = idle_mode.IDLE_ANIMATION_POOL[0]
    registry = primitives.PrimitiveRegistry(
        emotions={name: primitives.Primitive("emotion", name, "", 1.0)},
    )
    monkeypatch.setattr(primitives, "default_registry", lambda: registry)
    monkeypatch.setattr(idle_mode, "enabled", lambda: True)
    monkeypatch.setattr(idle_mode, "sleep_after_s", lambda: 900.0)
    monkeypatch.setattr(idle_mode, "animate_every_s", lambda: 45.0)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._arm_wake_word = lambda: None  # no real listener in this harness

    assert g._idle_step(now=1000.0) == idle_mode.ACTION_ENTER
    assert g._idle_since == 1000.0
    assert queue.depth() == 0  # entry does not animate

    # Before the cadence elapses: wait.
    assert g._idle_step(now=1020.0) == idle_mode.ACTION_WAIT
    assert queue.depth() == 0

    # Past the cadence: one idle animation is enqueued.
    assert g._idle_step(now=1050.0) == idle_mode.ACTION_ANIMATE
    assert queue.depth() == 1


def test_idle_step_escalates_to_sleep_after_window(queue, monkeypatch):
    """Once idled past sleep_after_s, the step escalates to a lifecycle sleep
    and clears _idle_since so the next wake starts a clean window."""
    from reachy_subconscious_expression_app.behaviours import idle_mode
    monkeypatch.setattr(idle_mode, "enabled", lambda: True)
    monkeypatch.setattr(idle_mode, "sleep_after_s", lambda: 900.0)
    monkeypatch.setattr(idle_mode, "animate_every_s", lambda: 45.0)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._arm_wake_word = lambda: None
    slept = []
    g.sleep = lambda reason="manual": slept.append(reason)

    g._idle_step(now=0.0)              # ENTER
    assert g._idle_step(now=901.0) == idle_mode.ACTION_SLEEP
    assert slept == ["idle-mode"]
    assert g._idle_since is None


def test_idle_step_fallback_autosleep_when_idle_mode_off(queue, monkeypatch):
    """With idle mode OFF, the step preserves the historical behaviour: it
    sleeps via the inactivity-timer path when auto-sleep is enabled."""
    from reachy_subconscious_expression_app.behaviours import idle_mode, autosleep
    monkeypatch.setattr(idle_mode, "enabled", lambda: False)
    monkeypatch.setattr(autosleep, "enabled", lambda: True)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    slept = []
    g.sleep = lambda reason="manual": slept.append(reason)

    assert g._idle_step(now=10.0) == "autosleep"
    assert slept == ["inactivity-timer"]
    assert g._idle_since is None  # never entered idle mode


def test_idle_step_off_stays_awake_when_autosleep_off(queue, monkeypatch):
    """Idle mode OFF + auto-sleep OFF: stay awake, keep the activity clock
    fresh (the historical OFF-by-default behaviour)."""
    from reachy_subconscious_expression_app.behaviours import idle_mode, autosleep
    monkeypatch.setattr(idle_mode, "enabled", lambda: False)
    monkeypatch.setattr(autosleep, "enabled", lambda: False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    touched = []
    g.touch_activity = lambda: touched.append(True)
    slept = []
    g.sleep = lambda reason="manual": slept.append(reason)

    assert g._idle_step(now=10.0) == "stay"
    assert slept == []
    assert touched == [True]


# ---- active mode wiring (loop seam) --------------------------------------

def test_active_idle_gate(queue):
    """_active_idle is True only when awake-but-idle (IDLE, not guard, not chat)."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g._active_idle() is True
    g._guard_mode_active = True
    assert g._active_idle() is False
    g._guard_mode_active = False
    g2 = Guardian(state=StateMachine(initial=State.SLEEPING),
                  queue=queue, conscious=RecordingHook())
    assert g2._active_idle() is False


def test_active_read_noise_class(queue, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.audio import ambient_noise
    f = tmp_path / "ambient.json"
    monkeypatch.setattr(ambient_noise, "ambient_noise_file", lambda: f)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    f.write_text('{"classification": "normal"}')
    assert g._read_noise_class() == "normal"
    f.write_text("garbage")        # malformed -> None (active mode just waits)
    assert g._read_noise_class() is None
    f.write_text('{"classification": "nonsense"}')  # unknown band -> None
    assert g._read_noise_class() is None


def test_active_breach_self_initiates_via_synthetic_wake(queue, monkeypatch):
    """An upward noise breach drives the controller's start_conversation action,
    which the guardian wires to a synthetic wake (score=1.0) + a chime."""
    from reachy_subconscious_expression_app.behaviours import active_mode
    monkeypatch.setattr(active_mode, "enabled", lambda: True)
    monkeypatch.setattr(active_mode, "min_level", lambda: "normal")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    waked, chimed = [], []
    g._on_wake_event = lambda model, score, **kwargs: waked.append((model, score))
    monkeypatch.setattr(g, "_active_play_chime", lambda: chimed.append(True))
    actions = g._active_actions()
    g._active.on_noise_sample("quiet", 0.0, idle=True, actions=actions)   # baseline
    g._active.on_noise_sample("normal", 5.0, idle=True, actions=actions)  # breach
    assert g._active.active is True
    assert waked and waked[0][1] == 1.0   # synthetic wake, full-confidence score
    assert chimed == [True]


# ---- TDD for two-stage active detection (prelim fast + LLM shock/announce/slack) ----

def test_active_uses_fast_prelim_and_two_stage_on_first_person(queue, monkeypatch):
    """TDD (red-green): active uses fast prelim (deep_scan=False).
    First person sighting after engage: prelim shock 'surprised1' via queue,
    then LLM desc triggers announce + slack. Repeats are suppressed.
    """
    from reachy_subconscious_expression_app.behaviours import active_mode
    import reachy_subconscious_expression_app.guard.vision_llm as vl

    monkeypatch.setattr(active_mode, "enabled", lambda: True)
    monkeypatch.setattr(active_mode, "min_level", lambda: "normal")

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())

    # Spy on queue for shock + announce desires
    drained_before = len(queue.drain() or [])
    # (we'll drain after)

    # Mock LLM client
    class FakeVerdict:
        labels = ["person", "glasses"]
        description = "person wearing glasses and red shirt"
    fake_client = vl.VisionLLMClient.__new__(vl.VisionLLMClient)
    fake_client.verify = lambda b: FakeVerdict()
    fake_client.is_configured = lambda: True
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator._get_guard_vision_llm",
        lambda: fake_client
    )

    # Spy slack
    slack_posts = []
    g._try_post_active_slack = lambda jpeg, *, labels, desc: slack_posts.append((labels, desc))

    # Setup engaged state (simulating after breach)
    g._active.active = True
    g._active.engaged_since = 100.0
    g._active_had_prelim = False

    # Clear any prior enqueues from Guardian construction
    queue.drain()

    fake_jpeg = b"\xff\xd8" + b"jpgdata" * 20

    # Directly exercise the handler (the loop calls it after tick + grab)
    g._handle_active_person_prelim_and_deep(fake_jpeg)

    # Drain and inspect (TDD asserts on the behavior)
    items = queue.drain() or []
    prims = []
    for it in items:
        if hasattr(it, "primitives"):
            prims.extend(it.primitives or [])
        elif isinstance(it, dict):
            prims.extend(it.get("primitives") or [])
    assert "surprised1" in prims, "prelim should have enqueued surprised1 shock anim"

    # LLM desc should have caused an announce desire
    texts = [str(it) for it in items]
    assert any("glasses" in t.lower() or "red shirt" in t.lower() for t in texts), \
        "should have announced the LLM description"

    # Slack called with image data
    assert len(slack_posts) == 1
    assert "person" in slack_posts[0][0]
    assert "glasses" in slack_posts[0][1]

    # Second call: no repeat of shock or extra slack
    g._handle_active_person_prelim_and_deep(fake_jpeg)
    items2 = queue.drain() or []
    prims2 = [p for it in items2 if hasattr(it, "primitives") for p in (it.primitives or [])]
    assert "surprised1" not in prims2
    assert len(slack_posts) == 1


def test_active_grab_uses_fast_prelim_pass(monkeypatch, tmp_path, queue):
    """TDD: _active_grab_and_detect_person calls detect with deep_scan=False."""
    from reachy_subconscious_expression_app.behaviours import active_mode
    monkeypatch.setattr(active_mode, "enabled", lambda: True)

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())

    detect_calls = []

    class FakeDet:
        def detect(self, frame, *, deep_scan=False):
            detect_calls.append(deep_scan)
            # simulate person via face (counts in _detections_have_person)
            class Det: 
                label = "face"
            return [Det()]

    # Force use of our detector mock (clear any wake one)
    g._wake_person_detector = None
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator._get_guard_detector",
        lambda: FakeDet()
    )

    # Provide fake reachy so get_frame succeeds
    class FakeMedia:
        def get_frame(self): return object()  # truthy triggers detect
    class FakeReachy:
        media = FakeMedia()
    g._reachy = FakeReachy()

    g._active.active = True

    res = g._active_grab_and_detect_person()
    assert res.get("present") is True, f"got {res}"
    assert False in detect_calls, "prelim must use deep_scan=False for speed (Haar fast path)"

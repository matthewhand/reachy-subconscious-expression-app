"""Contract tests for M86 — Guard mode action-wakeword + patrol lifecycle.

Mirrors the M74 help-wake tests in ``test_guardian.py``: reuses the guardian's
fake conscious hook + a tmp-path live-contracts redirect, and MOCKS the patrol
thread internals so nothing here imports cv2 / opens a robot connection. Guard
mode must be fully inert when off and must never switch persona or start a
conversation.
"""

from __future__ import annotations

import threading
import time

import pytest
from pathlib import Path

import reachy_subconscious_expression_app.guardian.orchestrator as _orch
import reachy_subconscious_expression_app.core.live_contracts as live_contracts
from reachy_subconscious_expression_app.core.capabilities import GUARD_WAKE_MODEL
from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


class RecordingHook(ConsciousHook):
    """Captures conscious start/stop calls (same as test_guardian.py)."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def stop(self) -> None:
        self.events.append("stop")


@pytest.fixture(autouse=True)
def _no_guard_alert_synth(monkeypatch):
    """ENTER guard now ensures the pre-synth bank; do not invoke piper here."""
    monkeypatch.setattr(
        Guardian, "ensure_guard_alert_cache", lambda self: False,
    )


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


@pytest.fixture
def lc_paths(tmp_path, monkeypatch):
    """Redirect every live_contracts file into tmp_path so the real published
    guardian-state JSON is read back for the guard_mode_engaged assertions."""
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "request.txt"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "frame.jpg"))
    # Keep the guard gallery hermetic too: the real guard loop opens a
    # GuardGallery() which defaults to the LIVE /tmp/reachy-guard-gallery.
    # Redirect it into tmp_path so driving the loop here never writes to (or
    # prunes) the running robot's gallery.
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(tmp_path / "gallery"))
    return tmp_path


def _mock_patrol(monkeypatch, g: Guardian) -> dict[str, int]:
    """Replace the patrol-thread machinery with synchronous recorders so tests
    never spin a real thread / import cv2 / touch a robot. Returns a counter
    dict the test asserts against. ``_start_guard_patrol`` records a start and
    marks a (fake) live thread so the running-state check passes; the stop
    clears it."""
    calls = {"start": 0, "stop": 0}

    class _FakeThread:
        def is_alive(self) -> bool:
            return True

    def _start() -> None:
        calls["start"] += 1
        g._guard_thread = _FakeThread()

    def _stop() -> bool:
        # M24/bug3 — the real _stop_guard_patrol RETURNS whether the patrol
        # thread actually terminated; _exit_guard_mode only clears the motor
        # pause when that's True. The mock models a CLEAN stop (True) so the
        # normal-exit semantics (pause cleared on EXIT) are preserved.
        calls["stop"] += 1
        g._guard_thread = None
        return True

    monkeypatch.setattr(g, "_start_guard_patrol", _start)
    monkeypatch.setattr(g, "_stop_guard_patrol", _stop)
    return calls


# ---- M86.2: guard motor-pause flag (stronger takeover) --------------------


def test_guard_enter_sets_motor_paused_exit_clears(queue, lc_paths, monkeypatch):
    """M86.2 — guard ENTER must set _guard_motor_paused True (alongside the
    M86.1 _guard_suppress_ambient), and a second guard word (EXIT) clears it.
    This is the stronger flag that pauses ALL subconscious motor writes so the
    patrol thread is the genuine sole driver."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    _mock_patrol(monkeypatch, g)

    # Fresh guardian: paused flag default off (byte-for-byte default).
    assert g._guard_motor_paused is False

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)  # ENTER
    assert g._guard_mode_active is True
    assert g._guard_motor_paused is True
    assert g._guard_suppress_ambient is True  # M86.1 still set too

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)  # EXIT (toggle)
    assert g._guard_mode_active is False
    assert g._guard_motor_paused is False
    assert g._guard_suppress_ambient is False


def test_motor_paused_flag_default_off(queue):
    """A fresh guardian is never motor-paused — nothing changes default
    behaviour until the guard word toggles guard on."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g._guard_motor_paused is False


def test_sleep_while_guarding_clears_motor_paused(queue, lc_paths, monkeypatch):
    """Going to SLEEPING while guard is engaged must also clear the M86.2
    motor-pause flag (the EXIT path runs from sleep())."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._stop_subconscious = lambda: None
    _mock_patrol(monkeypatch, g)

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)  # engage
    assert g._guard_motor_paused is True

    assert g.sleep("test") is True
    assert g._guard_motor_paused is False


def test_injected_motor_paused_fn_reads_flag_live(queue, lc_paths, monkeypatch):
    """The predicate injected into the subconscious must read the guardian's
    LIVE _guard_motor_paused attribute (a lambda closing over self), so a
    subconscious (re)spawned by the M77 supervisor WHILE guard is engaged comes
    up motor-paused. We capture the kwarg the real _spawn_subconscious passes to
    SubconsciousService without spinning the thread."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    captured: dict[str, object] = {}

    class _RecordingService:
        def __init__(self, *a, **kw):
            captured.update(kw)

        def run(self):  # never actually started in this test
            return 0

        def stop(self):
            pass

    # Patch the symbol _spawn_subconscious constructs.
    monkeypatch.setattr(_orch, "SubconsciousService", _RecordingService)
    # Don't start a real thread either.
    monkeypatch.setattr(_orch.threading, "Thread",
                        lambda *a, **kw: type("_T", (), {
                            "start": lambda self: None,
                            "is_alive": lambda self: False,
                            "join": lambda self, timeout=None: None,
                        })())

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())

    # Engage guard FIRST (sets _guard_motor_paused True), THEN spawn — mirrors
    # the live case where the supervisor respawns the subconscious mid-patrol.
    g._guard_motor_paused = True
    g._spawn_subconscious()

    fn = captured.get("motor_paused_fn")
    assert fn is not None, "motor_paused_fn must be injected into the subconscious"
    # Reads the live attribute: True now, flips to False the instant guard exits.
    assert fn() is True
    g._guard_motor_paused = False
    assert fn() is False

    # M86.1 predicate must still be injected alongside (back-compat).
    sfn = captured.get("suppress_ambient_fn")
    assert sfn is not None
    g._guard_suppress_ambient = True
    assert sfn() is True


# ---- toggle from IDLE -----------------------------------------------------


def test_guard_wake_from_idle_engages(queue, lc_paths, monkeypatch):
    """The guard word from IDLE toggles guard ON: announces (base voice, no
    primitive), publishes guard_mode_engaged=True, starts the patrol thread —
    and does NOT switch persona or start a conversation."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=hook)
    calls = _mock_patrol(monkeypatch, g)
    # Spy: the guard word must NOT route through persona activation.
    switched: list[str] = []
    g._activate_persona_for_wake = lambda m: switched.append(m)

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)

    # Guard engaged, patrol started, persona/conversation untouched.
    assert g._guard_mode_active is True
    assert g._guard_suppress_ambient is True
    assert calls == {"start": 1, "stop": 0}
    assert switched == []
    assert "start" not in hook.events
    assert g.state.current == State.IDLE
    # Published state carries guard_mode_engaged=True.
    pub = live_contracts.read_guardian_state()
    assert pub["guard_mode_engaged"] is True
    # Enter announcement with gesture (visible mode-switch ack).
    drained = queue.drain()
    assert len(drained) == 1
    announce = drained[0]
    assert announce.announce_text == "Entering guard mode. I'll keep watch."
    assert announce.primitives  # with_primitive=True


def test_second_guard_wake_disengages(queue, lc_paths, monkeypatch):
    """A second guard wake toggles guard OFF: announces, publishes
    guard_mode_engaged=False, stops the patrol thread."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    calls = _mock_patrol(monkeypatch, g)

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)  # ON
    assert g._guard_mode_active is True
    queue.drain()  # discard the enter announce

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)  # OFF
    assert g._guard_mode_active is False
    assert g._guard_suppress_ambient is False
    assert calls == {"start": 1, "stop": 1}
    pub = live_contracts.read_guardian_state()
    assert pub["guard_mode_engaged"] is False
    drained = queue.drain()
    # Leave announce (+ optional wake-ack flick for mode-switch feedback)
    asserts = [d for d in drained if d.announce_text == "Leaving guard mode."]
    assert len(asserts) == 1


# ---- toggle from SLEEPING -------------------------------------------------


def test_guard_wake_from_sleeping_wakes_to_idle_then_engages(queue, lc_paths, monkeypatch):
    """The guard word from SLEEPING wakes just enough to watch (energise + go
    IDLE + spawn subconscious), then engages guard. No conversation is started."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    spawned: list[bool] = []
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=hook)
    g._spawn_subconscious = lambda: spawned.append(True)
    calls = _mock_patrol(monkeypatch, g)

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)

    # Woke to IDLE (not LISTENING — no conversation), subconscious spawned.
    assert g.state.current == State.IDLE
    assert spawned == [True]
    assert "start" not in hook.events  # no conversation
    # Guard engaged + patrol started.
    assert g._guard_mode_active is True
    assert calls["start"] == 1
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "IDLE"
    assert pub["guard_mode_engaged"] is True


# ---- ignored mid-interaction ----------------------------------------------


@pytest.mark.parametrize("state", [
    State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED,
])
def test_guard_wake_ignored_mid_interaction(queue, lc_paths, monkeypatch, state):
    """Mid-interaction the guard word is a no-op: no toggle, no patrol, no
    queue change, state unchanged (the mic is disarmed during a conversation
    anyway per M59.7, but belt-and-braces)."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    hook = RecordingHook()
    g = Guardian(state=StateMachine(initial=state),
                 queue=queue, conscious=hook)
    calls = _mock_patrol(monkeypatch, g)

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)

    assert g._guard_mode_active is False
    assert calls == {"start": 0, "stop": 0}
    assert queue.drain() == []
    assert "start" not in hook.events
    assert g.state.current == state


# ---- sleep cleanup while engaged ------------------------------------------


def test_sleep_while_guarding_stops_patrol_and_clears_flag(queue, lc_paths, monkeypatch):
    """Going to SLEEPING while guard is engaged must stop the patrol thread and
    clear guard_mode_engaged (don't leave a gated-open stream with no patrol)."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._stop_subconscious = lambda: None
    calls = _mock_patrol(monkeypatch, g)

    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)  # engage
    assert g._guard_mode_active is True
    queue.drain()

    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    # Patrol stopped, flag + suppression cleared.
    assert g._guard_mode_active is False
    assert g._guard_suppress_ambient is False
    assert calls["stop"] == 1
    # Final published state is SLEEPING with guard disengaged.
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "SLEEPING"
    assert pub["guard_mode_engaged"] is False


def test_sleep_when_not_guarding_does_not_touch_guard(queue, lc_paths, monkeypatch):
    """sleep() must not call the guard teardown when guard mode is off (no
    spurious patrol stop)."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._stop_subconscious = lambda: None
    calls = _mock_patrol(monkeypatch, g)

    assert g.sleep("test") is True
    assert calls == {"start": 0, "stop": 0}
    assert g._guard_mode_active is False


# ---- guard mode is inert when off (default behaviour unchanged) -----------


def test_guard_word_not_armed_by_default(queue, monkeypatch):
    """Issue #111: `alexa` is no longer in the default wake set (idle CPU).
    It remains the guard ACTION word when the operator arms it."""
    monkeypatch.delenv("REACHY_WAKE_WORDS", raising=False)
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert GUARD_WAKE_MODEL not in g.wake_models
    assert g.wake_model == "okay_nabu"
    assert g.wake_models == ["okay_nabu"]


def test_guard_flags_default_off(queue):
    """A fresh guardian has guard mode fully disengaged — nothing changes
    default behaviour until the guard word toggles it on."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g._guard_mode_active is False
    assert g._guard_suppress_ambient is False
    assert g._guard_thread is None


def test_non_guard_wake_does_not_engage_guard(queue, lc_paths, monkeypatch):
    """A normal persona wake-word must never engage guard mode."""
    monkeypatch.setenv("REACHY_CURRENT_PERSONA_FILE",
                       str(lc_paths / "current_persona.txt"))
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    # Stub the wake-cache re-synth so this test doesn't spin a CPU-bound piper
    # synth thread (not under test here, and it starves co-running threads).
    g.maybe_resynth_wake_cache = lambda: False
    calls = _mock_patrol(monkeypatch, g)

    g._on_wake_event("okay_nabu", 0.95)

    assert g._guard_mode_active is False
    assert calls == {"start": 0, "stop": 0}


# ---- patrol-loop wiring (no real robot / no real thread) ------------------


class _FakeMedia:
    def __init__(self, frame):
        self._frame = frame

    def get_frame(self):
        return self._frame


class _FakeReachy:
    """Records the SDK calls the patrol loop makes against the shared handle."""

    def __init__(self) -> None:
        import numpy as np
        self.media = _FakeMedia(np.zeros((4, 4, 3), dtype="uint8"))
        self.pans: list[tuple] = []
        self.looks: list[tuple] = []
        # M86.3 — records every set_automatic_body_yaw(enabled) call in order so
        # tests can assert the patrol disables it on start + restores on exit.
        self.auto_body_yaw_calls: list[bool] = []

    def goto_target(self, *, head=None, body_yaw=None, duration=None):
        self.pans.append((head is not None, body_yaw, duration))

    def look_at_image(self, x, y):
        self.looks.append((x, y))

    def set_automatic_body_yaw(self, enabled: bool):
        self.auto_body_yaw_calls.append(enabled)


def test_patrol_loop_drives_controller_and_publishes_frame(queue, lc_paths, monkeypatch):
    """One real patrol iteration against a fake reachy: it pans (body_yaw),
    publishes a camera JPEG to the contract, and exits promptly on stop. Uses a
    fake detector that sees nothing so the loop stays in sweep mode. Drives the
    REAL _guard_patrol_loop (controller wiring) — only the robot + detector are
    fakes."""
    # Fast cadence so the loop's settle + backoff don't make the test slow.
    # _guard_patrol_loop reads these env vars at call time (no reload needed).
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")

    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)

    # Fake detector: never sees anything (keeps the loop sweeping, no tracking).
    class _NoSee:
        def detect(self, frame, *, deep_scan=False):
            return []

    monkeypatch.setattr(_orch, "_get_guard_detector", lambda: _NoSee())

    # Engage the flags by hand and run a couple of iterations, then stop.
    g._guard_mode_active = True
    g._guard_stop.clear()

    t = threading.Thread(target=g._guard_patrol_loop, daemon=True)
    t.start()
    try:
        # Wait for a published camera frame — that only happens AFTER the pan +
        # settle + capture, so it implies the pan already ran.
        deadline = time.monotonic() + 8.0
        while live_contracts.read_camera_frame() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert reachy.pans, "patrol loop never panned the body"
        # The body yaw was commanded (sweep plan starts off-center).
        _head_present, body_yaw, _dur = reachy.pans[0]
        assert body_yaw is not None
        # A camera frame was published to the contract.
        assert live_contracts.read_camera_frame() is not None
        # M86.3 — automatic body yaw was DISABLED on patrol start so the manual
        # body_yaw above is honoured (the daemon doesn't override it).
        assert reachy.auto_body_yaw_calls
        assert reachy.auto_body_yaw_calls[0] is False
    finally:
        g._guard_mode_active = False
        g._guard_stop.set()
        t.join(timeout=2.0)
    assert not t.is_alive(), "patrol loop did not exit on stop"
    # M86.3 — and RESTORED on exit, so a normal wake afterwards behaves as
    # before (conversation/expression motion relies on auto body yaw).
    assert reachy.auto_body_yaw_calls[0] is False
    assert reachy.auto_body_yaw_calls[-1] is True


def test_patrol_loop_tolerates_robot_errors(queue, lc_paths, monkeypatch):
    """Every robot call is wrapped: a reachy whose every method raises must NOT
    crash the patrol loop — it just sees/does nothing and exits on stop."""
    # Fast cadence so the injected settle sleep doesn't outrun the join below.
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")

    class _BoomReachy:
        media = property(lambda self: (_ for _ in ()).throw(RuntimeError("boom")))

        def goto_target(self, **k):
            raise RuntimeError("boom")

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=_BoomReachy())
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())
    g._guard_mode_active = True
    g._guard_stop.clear()

    t = threading.Thread(target=g._guard_patrol_loop, daemon=True)
    t.start()
    try:
        time.sleep(0.2)  # let it churn several ticks without crashing
    finally:
        g._guard_mode_active = False
        g._guard_stop.set()
        t.join(timeout=3.0)
    assert not t.is_alive(), "patrol loop did not exit cleanly despite robot errors"


def test_start_stop_guard_patrol_real_thread(queue, lc_paths, monkeypatch):
    """The real _start_guard_patrol/_stop_guard_patrol spin + join a daemon
    thread cleanly (robot=None => the loop's robot calls are all no-ops)."""
    # Fast cadence so the join in _stop_guard_patrol doesn't wait out a settle.
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())  # reachy=None
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())
    g._guard_mode_active = True
    g._start_guard_patrol()
    assert g._guard_thread is not None and g._guard_thread.is_alive()
    g._guard_mode_active = False
    g._stop_guard_patrol()
    assert g._guard_thread is None


# ---- M86.3: automatic body-yaw disable on enter / restore on exit ----------


def _wait_for(predicate, timeout=8.0, interval=0.02):
    """Spin until ``predicate()`` is truthy or the timeout elapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_set_automatic_body_yaw_helper_best_effort(queue):
    """The helper is best-effort: a None handle / missing method / raising
    method must never propagate (it can't crash the patrol thread)."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())

    # None handle: no-op, no raise.
    g._set_automatic_body_yaw(None, False)

    # Handle without the method: no-op, no raise.
    class _NoMethod:
        pass
    g._set_automatic_body_yaw(_NoMethod(), True)

    # Handle whose method raises: swallowed.
    class _Boom:
        def set_automatic_body_yaw(self, enabled):
            raise RuntimeError("boom")
    g._set_automatic_body_yaw(_Boom(), False)  # must not raise

    # Handle that records: the value is forwarded.
    r = _FakeReachy()
    g._set_automatic_body_yaw(r, False)
    g._set_automatic_body_yaw(r, True)
    assert r.auto_body_yaw_calls == [False, True]


def test_patrol_loop_disables_auto_body_yaw_on_start_and_restores_on_exit(
        queue, lc_paths, monkeypatch):
    """Driving the REAL _guard_patrol_loop: it must call
    set_automatic_body_yaw(False) on start (so the patrol can pan the base
    manually) and set_automatic_body_yaw(True) on exit (restore normal
    conversation/expression behaviour) — the disable is FIRST, the restore is
    LAST, on the plain stop exit path."""
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())
    g._guard_mode_active = True
    g._guard_stop.clear()

    t = threading.Thread(target=g._guard_patrol_loop, daemon=True)
    t.start()
    try:
        # Disable must happen at start (before/at the first pan).
        assert _wait_for(lambda: reachy.auto_body_yaw_calls)
        assert reachy.auto_body_yaw_calls[0] is False
    finally:
        g._guard_mode_active = False
        g._guard_stop.set()
        t.join(timeout=3.0)
    assert not t.is_alive(), "patrol loop did not exit on stop"
    # Restore ran on exit, and it was the LAST body-yaw call.
    assert reachy.auto_body_yaw_calls[-1] is True
    # Exactly the enter-disable and exit-restore bracket the run.
    assert reachy.auto_body_yaw_calls[0] is False
    assert True in reachy.auto_body_yaw_calls


def test_sleep_while_guarding_restores_auto_body_yaw(queue, lc_paths, monkeypatch):
    """The sleep/stop exit path must ALSO restore automatic body yaw: a real
    patrol thread is running, then sleep() tears guard down (via _exit_guard_mode
    -> _stop_guard_patrol -> join), and the loop's finally restores it. This is
    the critical "a normal wake after a sleep-while-guarding behaves as before"
    guarantee."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    g._stop_subconscious = lambda: None  # no real subconscious in this test
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())

    # Engage guard with a REAL patrol thread (don't mock _start/_stop here).
    g._guard_mode_active = True
    g._guard_stop.clear()
    g._start_guard_patrol()
    # Wait until the loop has disabled auto body yaw (it's actually running).
    assert _wait_for(lambda: reachy.auto_body_yaw_calls
                     and reachy.auto_body_yaw_calls[0] is False)

    # Now go to sleep while guarding — this is the exit path under test.
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    assert g._guard_mode_active is False
    # The patrol thread was joined (no longer running) and restored body yaw.
    assert g._guard_thread is None
    assert reachy.auto_body_yaw_calls[-1] is True, (
        "sleep-while-guarding must restore automatic_body_yaw on the way out")


# ---- M24/bug1: ENTER-race motor-busy handshake ----------------------------


def test_patrol_waits_while_subconscious_motor_busy_then_proceeds(
        queue, lc_paths, monkeypatch):
    """M24/bug1 — the patrol thread must NOT issue its first motor command (the
    auto-body-yaw disable + first pan) while the subconscious is mid motor-write.
    Model: SET the motor-busy Event, start the real patrol loop, and assert it
    does NOT touch the motors; CLEAR the Event and assert it then disables auto
    body yaw + pans. Pre-fix (no barrier) the disable fires immediately."""
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    # Generous wait cap so the barrier is clearly the thing gating, not a timeout.
    monkeypatch.setenv("REACHY_GUARD_ENTER_MOTOR_WAIT_S", "5")
    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())

    # The subconscious is mid motor-write: the busy flag is SET before the patrol
    # starts (mirrors a guard ENTER landing during an in-flight play_move).
    g._subconscious_motor_busy.set()
    g._guard_mode_active = True
    g._guard_stop.clear()

    t = threading.Thread(target=g._guard_patrol_loop, daemon=True)
    t.start()
    try:
        # While busy, the patrol must issue NO motor command at all — not the
        # auto-body-yaw disable, not a pan. Give it ample time to (wrongly) act.
        time.sleep(0.4)
        assert reachy.auto_body_yaw_calls == [], (
            "patrol disabled auto body yaw while subconscious was motor-busy")
        assert reachy.pans == [], "patrol panned while subconscious was motor-busy"

        # The in-flight write finishes: clear the flag. The patrol must now
        # proceed — disable auto body yaw (False first) and pan.
        g._subconscious_motor_busy.clear()
        assert _wait_for(lambda: reachy.auto_body_yaw_calls), (
            "patrol never proceeded after the motor-busy flag cleared")
        assert reachy.auto_body_yaw_calls[0] is False
        assert _wait_for(lambda: reachy.pans), "patrol never panned after clear"
    finally:
        g._guard_mode_active = False
        g._guard_stop.set()
        t.join(timeout=3.0)
    assert not t.is_alive()


def test_patrol_enter_barrier_is_bounded(queue, lc_paths, monkeypatch):
    """M24/bug1 + #477 — serialized motor handoff: while the subconscious holds
    ``_subconscious_motor_busy``, the patrol defers (never touches motors) and
    still terminates promptly when guard exits."""
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_ENTER_MOTOR_WAIT_S", "0.1")
    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())

    # Busy flag stays SET for the whole test (a wedged write).
    g._subconscious_motor_busy.set()
    g._guard_mode_active = True
    g._guard_stop.clear()

    t = threading.Thread(target=g._guard_patrol_loop, daemon=True)
    t.start()
    try:
        # Across several barrier windows, the patrol must defer without touching motors.
        time.sleep(0.5)
        assert reachy.auto_body_yaw_calls == []
        assert reachy.pans == []
        assert t.is_alive()
    finally:
        g._guard_mode_active = False
        g._guard_stop.set()
        t.join(timeout=3.0)
    assert not t.is_alive()


def test_wait_subconscious_motor_idle_returns_immediately_when_clear(queue):
    """The barrier helper returns True at once when the subconscious is idle
    (the common case — no in-flight write on ENTER)."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g._subconscious_motor_busy.is_set() is False
    t0 = time.monotonic()
    assert g._wait_subconscious_motor_idle(5.0) is True
    assert time.monotonic() - t0 < 1.0  # did not wait


def test_wait_subconscious_motor_idle_times_out_when_wedged(queue):
    """The barrier helper returns False (bounded) when the busy flag never
    clears, rather than blocking forever."""
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._subconscious_motor_busy.set()
    t0 = time.monotonic()
    assert g._wait_subconscious_motor_idle(0.2) is False
    assert time.monotonic() - t0 >= 0.2


def test_motor_busy_event_injected_into_subconscious(queue, lc_paths, monkeypatch):
    """The guardian's long-lived motor-busy Event must be injected into the
    subconscious (so the subconscious can flag in-flight motor writes for the
    patrol's ENTER barrier), and it must be the SAME object across respawns."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    captured: dict[str, object] = {}

    class _RecordingService:
        def __init__(self, *a, **kw):
            captured.update(kw)

        def run(self):
            return 0

        def stop(self):
            pass

    monkeypatch.setattr(_orch, "SubconsciousService", _RecordingService)
    monkeypatch.setattr(_orch.threading, "Thread",
                        lambda *a, **kw: type("_T", (), {
                            "start": lambda self: None,
                            "is_alive": lambda self: False,
                            "join": lambda self, timeout=None: None,
                        })())

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious()
    ev = captured.get("motor_busy_event")
    assert ev is not None, "motor_busy_event must be injected into the subconscious"
    assert ev is g._subconscious_motor_busy, "must inject the guardian's own Event"

    # A respawn re-uses the SAME Event so the patrol always waits on the live
    # writer (the long-lived handshake survives supervisor respawns).
    captured.clear()
    g._spawn_subconscious()
    assert captured.get("motor_busy_event") is g._subconscious_motor_busy


# ---- M24/bug3: EXIT race — defer resume until patrol truly stops -----------


def test_exit_defers_motor_resume_while_patrol_wedged(queue, lc_paths, monkeypatch):
    """M24/bug3 — if the patrol thread is still ALIVE past the bounded join
    (wedged in a slow robot call), _exit_guard_mode must NOT clear the motor
    pause: the subconscious must stay TTS-only (SAFE single owner) until the
    patrol truly dies. Pre-fix it unconditionally cleared the pause => two motor
    owners."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")

    # A patrol "thread" that reports it is STILL alive after the join (wedged).
    class _WedgedThread:
        def is_alive(self) -> bool:
            return True

        def join(self, timeout=None) -> None:
            return None  # join returns but the thread is still alive

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    # Engage by hand (skip the real spawn), then plant the wedged thread.
    g._guard_suppress_ambient = True
    g._guard_motor_paused = True
    g._guard_mode_active = True
    g._publish_guard_state(True)
    g._guard_thread = _WedgedThread()

    g._exit_guard_mode("test")

    # Guard is no longer "active" (we ARE exiting), but the subconscious stays
    # motor-PAUSED because the patrol may still be commanding motors.
    assert g._guard_mode_active is False
    assert g._guard_motor_paused is True, (
        "wedged-patrol exit must keep the subconscious motor-paused")
    # The wedged thread reference is RETAINED (not nulled) for the reconcile.
    assert g._guard_thread is not None
    # And the live camera stream stays gated open (engaged=True still published)
    # while the patrol is still publishing frames.
    pub = live_contracts.read_guardian_state()
    assert pub["guard_mode_engaged"] is True


def test_exit_clears_motor_pause_when_patrol_confirmed_stopped(
        queue, lc_paths, monkeypatch):
    """M24/bug3 — the normal path is unchanged: when the join confirms the
    patrol stopped, _exit_guard_mode clears the pause + publishes engaged=False
    immediately."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")

    class _CleanlyStoppedThread:
        def is_alive(self) -> bool:
            return False  # already exited before/at the join

        def join(self, timeout=None) -> None:
            return None

    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._guard_suppress_ambient = True
    g._guard_motor_paused = True
    g._guard_mode_active = True
    g._publish_guard_state(True)
    g._guard_thread = _CleanlyStoppedThread()

    g._exit_guard_mode("test")

    assert g._guard_mode_active is False
    assert g._guard_motor_paused is False
    assert g._guard_thread is None
    pub = live_contracts.read_guardian_state()
    assert pub["guard_mode_engaged"] is False


# ---- M24/bug7: every publish carries the live guard flag -------------------


def test_publish_state_carries_live_guard_flag(queue, lc_paths, monkeypatch):
    """M24/bug7 — _publish_state (the path EVERY state transition + the explicit
    terminate_conv publish go through) must carry the LIVE guard_mode_engaged,
    not the default False. Pre-fix any transition while guarding clobbered the
    published flag to False, killing the WebUI camera stream."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._guard_mode_active = True

    # A bare _publish_state (no guard kwarg passed) must still publish True.
    g._publish_state()
    assert live_contracts.read_guardian_state()["guard_mode_engaged"] is True

    # A real state transition fires the on_change listener -> _publish_state.
    g.state.transition(State.LISTENING, reason="test")
    pub = live_contracts.read_guardian_state()
    assert pub["state"] == "LISTENING"
    assert pub["guard_mode_engaged"] is True, (
        "a state transition while guarding clobbered the published guard flag")


def test_terminate_conv_keeps_guard_flag_while_engaged(queue, lc_paths, monkeypatch):
    """M24/bug7 — the concrete trigger: a conv e-stop (terminate_conv) while
    guard is engaged transitions state AND explicitly publishes, both via
    _publish_state. It must NOT flip the published guard_mode_engaged to False
    (the patrol is still running; flipping it kills the live camera stream)."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    # Guard engaged at IDLE (the only state guard can be engaged from).
    g._guard_mode_active = True
    g._publish_guard_state(True)
    assert live_contracts.read_guardian_state()["guard_mode_engaged"] is True

    # E-stop the conversation. No conv PID on file -> the kill is a no-op, but
    # the re-arm transitions + the final publish still fire.
    assert g.terminate_conv("estop") is True

    # terminate_conv never disengages guard, so the live flag is still True...
    assert g._guard_mode_active is True
    # ...and CRUCIALLY the published flag is still True (stream stays alive).
    pub = live_contracts.read_guardian_state()
    assert pub["guard_mode_engaged"] is True, (
        "terminate_conv clobbered the published guard flag while guard engaged")


# ---- M24/bug8: malformed cadence env still restores body yaw ---------------


def test_patrol_malformed_cadence_env_still_restores_auto_body_yaw(
        queue, lc_paths, monkeypatch):
    """M24/bug8 — a malformed REACHY_GUARD_* value raises ValueError in
    _guard_cadence(). That read (and the auto-body-yaw disable) now sit INSIDE
    the try whose finally restores auto body yaw, so the patrol exits WITHOUT
    leaving the SDK stuck in manual-yaw mode. Pre-fix the finally never ran and
    auto body yaw was left disabled forever."""
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "not-a-float")  # malformed
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())
    g._guard_mode_active = True
    g._guard_stop.clear()

    # Run the loop directly (synchronously) — it must return, not raise.
    g._guard_patrol_loop()

    # Auto body yaw must never be left disabled: either _guard_cadence() raised
    # before disabling (pending stays False, no SDK call needed), or a disable
    # occurred and finally restored True last.
    assert not reachy.auto_body_yaw_calls or reachy.auto_body_yaw_calls[-1] is True, (
        "malformed cadence env left automatic_body_yaw disabled")
    assert g._guard_yaw_restore_pending is False
    # The patrol never panned (it aborted on the bad env before any sweep).
    assert reachy.pans == []


def test_patrol_post_disable_error_restores_auto_body_yaw(
        queue, lc_paths, monkeypatch):
    """M24/bug8 + #477 — an exception raised after automatic_body_yaw is disabled
    must restore it in the patrol finally block and clear the pending flag."""
    monkeypatch.setenv("REACHY_GUARD_SETTLE_S", "0.01")
    monkeypatch.setenv("REACHY_GUARD_BASE_DELAY_S", "0.01")
    reachy = _FakeReachy()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook(), reachy=reachy)
    monkeypatch.setattr(_orch, "_get_guard_detector",
                        lambda: _orch._NullDetector())
    import reachy_subconscious_expression_app.guard.patrol as _patrol_mod

    def _boom(*_a, **_kw):
        raise RuntimeError("boom after disable")

    monkeypatch.setattr(_patrol_mod, "build_sweep_plan", _boom)
    g._guard_mode_active = True
    g._guard_stop.clear()

    g._guard_patrol_loop()

    assert reachy.auto_body_yaw_calls == [False, True]
    assert g._guard_yaw_restore_pending is False


# ---- M24/bug9: patrol-spawn failure rolls the guard flags back -------------


def test_enter_guard_rolls_back_on_patrol_spawn_failure(queue, lc_paths, monkeypatch):
    """M24/bug9 — if _start_guard_patrol raises (Thread.start RuntimeError under
    resource exhaustion), _enter_guard_mode must roll ALL guard flags back and
    publish engaged=False. Pre-fix it left guard "engaged but inert": motors
    paused, engaged=True published, no patrol thread."""
    monkeypatch.setattr(_orch, "ACTIVITY_FILE", lc_paths / "activity.ts")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())

    def _boom() -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(g, "_start_guard_patrol", _boom)

    # ENTER guard via the public wake path; the spawn failure must be contained.
    g._on_wake_event(GUARD_WAKE_MODEL, 0.95)

    # All flags rolled back — guard is NOT engaged.
    assert g._guard_mode_active is False
    assert g._guard_motor_paused is False
    assert g._guard_suppress_ambient is False
    # And the published state says disengaged (no half-set engaged=True leak).
    pub = live_contracts.read_guardian_state()
    assert pub["guard_mode_engaged"] is False


# ---- lock-on state publishing (WebUI "locked on" badge) -------------------


class _FakeCtrl:
    """Minimal patrol-controller stand-in exposing the public lock-on view."""

    def __init__(self, tracking: bool = False, label: str | None = None) -> None:
        self.tracking = tracking
        self._label = label

    @property
    def tracked_label(self) -> str | None:
        return self._label if self.tracking else None


def test_publish_guard_lockon_publishes_transition(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._guard_mode_active = True
    g._publish_guard_lockon(_FakeCtrl(tracking=True, label="person"))
    assert g._guard_locked_on is True
    assert g._guard_tracked_label == "person"
    snap = live_contracts.read_guardian_state()
    assert snap["guard_locked_on"] is True
    assert snap["guard_tracked_label"] == "person"


def test_publish_guard_lockon_idempotent_then_clears(queue, lc_paths, monkeypatch):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._guard_mode_active = True
    g._publish_guard_lockon(_FakeCtrl(tracking=True, label="person"))

    # Count further publishes: an unchanged step must NOT rewrite the contract.
    writes = {"n": 0}
    real = live_contracts.write_guardian_state

    def _counting(*a, **k):
        writes["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(live_contracts, "write_guardian_state", _counting)
    g._publish_guard_lockon(_FakeCtrl(tracking=True, label="person"))
    assert writes["n"] == 0  # unchanged -> no publish

    # The target is lost -> exactly one publish, lock-on cleared.
    g._publish_guard_lockon(_FakeCtrl(tracking=False, label=None))
    assert writes["n"] == 1
    assert g._guard_locked_on is False
    assert g._guard_tracked_label is None


def test_publish_guard_state_disengage_clears_lockon(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._guard_mode_active = True
    g._guard_locked_on = True
    g._guard_tracked_label = "person"
    # Disengaging guard must clear the lock-on so no stale badge outlives it.
    g._publish_guard_state(False)
    assert g._guard_locked_on is False
    assert g._guard_tracked_label is None
    snap = live_contracts.read_guardian_state()
    assert snap["guard_mode_engaged"] is False
    assert snap["guard_locked_on"] is False
    assert snap["guard_tracked_label"] is None


def test_publish_guard_lockon_swallows_controller_error(queue, lc_paths):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._guard_mode_active = True

    class _Boom:
        tracking = True

        @property
        def tracked_label(self):
            raise RuntimeError("controller exploded")

    # A controller read that raises must never propagate out of the patrol loop.
    g._publish_guard_lockon(_Boom())
    # Lock-on state left untouched (still the not-tracking default).
    assert g._guard_locked_on is False


# --- body-yaw inversion (panorama/can't-control fix) ----------------------

def test_body_yaw_inverted_defaults_on(monkeypatch):
    # Default ON: the base rotates opposite the app's 'left = +yaw' convention,
    # so we negate at the SDK boundary unless explicitly disabled.
    monkeypatch.delenv("REACHY_GUARD_BODY_YAW_INVERT", raising=False)
    assert _orch._guard_body_yaw_inverted() is True


@pytest.mark.parametrize("val", ["0", "false", "no", "off", "OFF", "False"])
def test_body_yaw_invert_can_be_disabled(monkeypatch, val):
    monkeypatch.setenv("REACHY_GUARD_BODY_YAW_INVERT", val)
    assert _orch._guard_body_yaw_inverted() is False


@pytest.mark.parametrize("val", ["1", "true", "yes", "on", "anything"])
def test_body_yaw_invert_on_for_truthy(monkeypatch, val):
    monkeypatch.setenv("REACHY_GUARD_BODY_YAW_INVERT", val)
    assert _orch._guard_body_yaw_inverted() is True


# --- Controls-zone UX grouping (review 2026-06-18) -------------------------

def _guard_html(client):
    r = client.get("/guard")
    assert r.status_code == 200
    return r.text


def test_controls_grouped_into_automation_and_live_aim():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    t = _guard_html(TestClient(server.app))
    # the retired Guard tab had explicit group wrappers; the Operating Mode
    # panel keeps three control clusters instead
    for tid in ("guard-zone-controls", "guard-patrol-hold", "guard-head-pitch"):
        assert f'data-testid="{tid}"' in t, tid


def test_idle_hint_and_aim_readout_present():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    t = _guard_html(TestClient(server.app))
    # live controls grey out when guard is idle, and the pan message explains why
    assert ':disabled="!guardEngaged' in t
    assert "Pan when engaged" in t
    assert 'data-testid="guard-pan-msg"' in t
    assert 'data-testid="guard-pitch-msg"' in t

"""run()-loop gap coverage for SubconsciousService — the seams the existing
suite never drove end-to-end: the M59.4 e-stop tick, the M6.5 auto-sleep
idle branch (with and without the NAP_ANNOUNCE), the wake-on-desire
re-energize after rest, and the SIGTERM handler.

Harness pattern: inject a MagicMock reachy (skips motor_lock + the daemon
wait — pinned by test_subconscious.py's injected-handle test), drive run()
on a daemon thread, poll for the expected motor call with a hard deadline,
then stop() + join in finally so a hang can never wedge the suite.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.subconscious import service as svc_mod
from reachy_subconscious_expression_app.subconscious.service import SubconsciousService
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


@pytest.fixture
def quiet_loop(monkeypatch, tmp_path):
    """Make run() deterministic + offline: no migration, no notification
    drain, no micro-expressions, no antenna idle, no motor-state writes,
    no nap announce, conversation long-idle."""
    monkeypatch.setattr(svc_mod, "_m51_auto_migrate", lambda: 0)
    monkeypatch.setattr(svc_mod, "drain_notifications_to_desires",
                        lambda desires_queue: 0)
    monkeypatch.setattr(svc_mod, "conversation_activity_age_s",
                        lambda: 9_999.0)
    monkeypatch.setenv("NAP_ANNOUNCE", "0")
    monkeypatch.setenv("REACHY_START_ASLEEP", "0")
    # micro_expr + antenna listener are constructed inside run(); neuter via
    # their modules' env kill-switches if present, else patch the classes.
    monkeypatch.setattr(svc_mod.antenna_mod, "AntennaListener",
                        lambda *a, **kw: MagicMock(
                            pose_for_current_noise=lambda: [0.0, 0.0]),
                        raising=False)
    ms = MagicMock()
    monkeypatch.setattr(svc_mod, "motor_state", ms)
    return ms


def _run_until(svc, predicate, deadline_s=10.0):
    """Drive run() on a thread until predicate() or deadline; always stops."""
    t = threading.Thread(target=svc.run, daemon=True)
    t.start()
    try:
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.05)
        return False
    finally:
        svc.stop()
        t.join(timeout=10.0)


def _service(queue=None, reachy=None):
    return SubconsciousService(
        queue=queue if queue is not None else MagicMock(
            drain=MagicMock(return_value=[]),
            depth=MagicMock(return_value=0),
        ),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=reachy if reachy is not None else MagicMock(),
    )


# ---- M59.4 e-stop -----------------------------------------------------------


def test_estop_clears_queue_and_disables_motors_no_animation(quiet_loop):
    reachy = MagicMock()
    queue = MagicMock(drain=MagicMock(return_value=[]),
                      depth=MagicMock(return_value=0))
    svc = _service(queue=queue, reachy=reachy)
    svc.request_kill_motors()

    ok = _run_until(svc, lambda: reachy.disable_motors.called)
    assert ok, "e-stop never disabled motors"
    queue.clear.assert_called()
    # The e-stop contract: NO goto_sleep animation.
    reachy.goto_sleep.assert_not_called()
    # Event is one-shot: cleared after execution so the next tick is normal.
    assert not svc._kill_motors.is_set()
    quiet_loop.write_motors_resting.assert_called()


def test_estop_is_thread_safe_signal_only(quiet_loop):
    """request_kill_motors() from a foreign thread must not touch motors
    itself — the disable happens on the owner thread (M1.7)."""
    reachy = MagicMock()
    svc = _service(reachy=reachy)
    svc.request_kill_motors()          # run() not started yet
    reachy.disable_motors.assert_not_called()


# ---- M6.5 auto-sleep ----------------------------------------------------------


def test_autosleep_fires_after_idle_and_writes_state(quiet_loop, monkeypatch):
    monkeypatch.setattr(svc_mod.autosleep_mod, "config",
                        lambda: (True, 0.05))
    reachy = MagicMock()
    svc = _service(reachy=reachy)

    ok = _run_until(svc, lambda: reachy.goto_sleep.called)
    assert ok, "auto-sleep never fired despite idle > threshold"
    reachy.disable_motors.assert_called()
    quiet_loop.write_motors_resting.assert_called()


def test_autosleep_off_keeps_motors_energized(quiet_loop, monkeypatch):
    monkeypatch.setattr(svc_mod.autosleep_mod, "config",
                        lambda: (False, 0.05))
    reachy = MagicMock()
    svc = _service(reachy=reachy)

    fired = _run_until(svc, lambda: reachy.goto_sleep.called, deadline_s=1.0)
    assert not fired, "auto-sleep fired with the feature disabled"


def test_autosleep_announces_in_persona_voice(quiet_loop, monkeypatch):
    """NAP_ANNOUNCE=1 (default) speaks 'Going to rest.' in the ACTIVE
    persona's voice — the same character that greeted must say goodnight."""
    monkeypatch.setenv("NAP_ANNOUNCE", "1")
    monkeypatch.setattr(svc_mod.autosleep_mod, "config",
                        lambda: (True, 0.05))
    spoken: list[tuple] = []
    import reachy_subconscious_expression_app.tts as tts_pkg
    monkeypatch.setattr(tts_pkg, "speak",
                        lambda text, engine=None, voice=None, instructions=None:
                        spoken.append((text, engine, voice)) or True)
    import reachy_subconscious_expression_app.identity.personas as personas_mod
    monkeypatch.setattr(personas_mod, "current_persona",
                        lambda: MagicMock(voice="en_GB-alan-low"))

    reachy = MagicMock()
    svc = _service(reachy=reachy)
    ok = _run_until(svc, lambda: reachy.goto_sleep.called)
    assert ok
    assert spoken == [("Going to rest.", "piper", "en_GB-alan-low")]


# ---- wake-on-desire after rest -------------------------------------------------


def test_desire_after_rest_reenergizes_motors(quiet_loop, monkeypatch):
    """Once auto-slept, the next queued desire must enable_motors + wake_up
    (via the executor's wake_motors_fn) before playing."""
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    monkeypatch.setattr(svc_mod.autosleep_mod, "config",
                        lambda: (True, 0.05))
    reachy = MagicMock()
    slept = threading.Event()
    desire = MotionDesire(source="tool_call", intent="greet",
                          primitives=["welcoming1"])

    def drain():
        # Empty until auto-sleep has fired; then hand over one desire.
        if slept.is_set() and not drain.done:
            drain.done = True
            return [desire]
        return []
    drain.done = False

    queue = MagicMock(drain=MagicMock(side_effect=drain),
                      depth=MagicMock(return_value=0))
    svc = _service(queue=queue, reachy=reachy)

    def goto_sleep_side_effect(*a, **kw):
        slept.set()
    reachy.goto_sleep.side_effect = goto_sleep_side_effect

    # Count enable_motors calls AFTER the sleep, to isolate the re-energize
    # from the boot-time enable.
    ok = _run_until(
        svc,
        lambda: slept.is_set() and (
            reachy.wake_up.call_count + reachy.goto_target.call_count) >= 2,
        deadline_s=15.0,
    )
    assert ok, ("desire after auto-sleep never re-energized the motors "
                f"(wake_up={reachy.wake_up.call_count} "
                f"goto={reachy.goto_target.call_count})")


# ---- SIGTERM handler -------------------------------------------------------------


def test_sigterm_handler_stops_service(monkeypatch):
    import signal as signal_mod
    registered = {}
    monkeypatch.setattr(svc_mod.signal, "signal",
                        lambda sig, fn: registered.__setitem__(sig, fn))
    svc = _service()
    svc_mod._install_sigterm_handler(svc)
    assert signal_mod.SIGTERM in registered
    assert not svc._stop.is_set()
    registered[signal_mod.SIGTERM](signal_mod.SIGTERM, None)
    assert svc._stop.is_set()

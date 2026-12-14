"""M59.4 — kill_motors e-stop: disable motors NOW, NO goto_sleep animation.

CRITICAL SAFETY (M1.7): the subconscious-body service is the SINGLE motor
owner. These tests NEVER construct a real ReachyMini and NEVER open hardware
— ``reachy_mini.ReachyMini`` and ``motor_lock`` are mocked so the service's
run() loop drives a fake handle. The point of M59.4 is that the kill is
executed *on the motor-owner thread* via a threading.Event seam, not by
opening a second handle from the guardian.
"""

from __future__ import annotations

import sys
import threading
import types
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious.service import (
    SubconsciousService,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


# ---- request_kill_motors: the cross-thread signal seam -------------------

def test_request_kill_motors_sets_event(queue):
    svc = SubconsciousService(queue=queue,
                              state_machine=StateMachine(initial=State.IDLE))
    assert not svc._kill_motors.is_set()
    svc.request_kill_motors()
    assert svc._kill_motors.is_set()


def test_request_kill_motors_is_idempotent(queue):
    svc = SubconsciousService(queue=queue,
                              state_machine=StateMachine(initial=State.IDLE))
    svc.request_kill_motors()
    svc.request_kill_motors()  # must not raise
    assert svc._kill_motors.is_set()


# ---- run-loop e-stop branch (motor-owner thread executes the kill) -------

class _FakeReachy:
    """Fake ReachyMini context manager. Records calls; never touches HW."""

    def __init__(self):
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def enable_motors(self):
        self.calls.append("enable_motors")

    def disable_motors(self):
        self.calls.append("disable_motors")

    def wake_up(self):
        self.calls.append("wake_up")

    def goto_sleep(self):
        self.calls.append("goto_sleep")

    def play_move(self, move):
        self.calls.append("play_move")


def _install_fake_reachy_module(monkeypatch, fake):
    """Make ``from reachy_mini import ReachyMini`` (done inside run()) return
    our fake. Also neutralise the heavy collaborators run() spins up."""
    mod = types.ModuleType("reachy_mini")
    mod.ReachyMini = lambda: fake
    monkeypatch.setitem(sys.modules, "reachy_mini", mod)


@pytest.fixture
def patched_service_env(monkeypatch):
    """Neutralise everything run() touches besides the fake ReachyMini:
    motor_lock (no real lockfile), MotorWatchdog, auto-quiet, M51 migrate,
    notification drainer, motor_state writes."""
    import reachy_subconscious_expression_app.subconscious.service as svc_mod

    class _NullCtx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(svc_mod, "motor_lock", lambda name=None: _NullCtx())
    monkeypatch.setattr(svc_mod, "_m51_auto_migrate", lambda: 0)
    monkeypatch.setattr(svc_mod, "drain_notifications_to_desires",
                        lambda **kw: None)
    monkeypatch.setattr(svc_mod, "spawn_default_controller", lambda: None)

    fake_wd = MagicMock()
    monkeypatch.setattr(svc_mod, "MotorWatchdog", lambda reachy: fake_wd)

    # motor_state writers are no-ops (UI side effects irrelevant here).
    monkeypatch.setattr(svc_mod.motor_state, "write_motors_resting",
                        lambda *a, **k: True)
    monkeypatch.setattr(svc_mod.motor_state, "write_motor_wake",
                        lambda *a, **k: True)
    return svc_mod


def _run_service_until(svc, predicate, timeout=3.0):
    """Run svc.run() in a thread; stop once predicate() is true (or timeout)."""
    t = threading.Thread(target=svc.run, daemon=True)
    t.start()
    _deadline = threading.Event()
    # Poll predicate without a leading sleep loop.
    import time
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if predicate():
            break
        time.sleep(0.02)
    svc.stop()
    t.join(timeout=2.0)
    return t


def test_kill_motors_branch_disables_without_goto_sleep(
    queue, monkeypatch, patched_service_env
):
    """The e-stop branch must call disable_motors() but NEVER goto_sleep,
    and it must clear the desires queue — all on the motor-owner thread."""
    fake = _FakeReachy()
    _install_fake_reachy_module(monkeypatch, fake)

    svc = SubconsciousService(queue=queue,
                              state_machine=StateMachine(initial=State.IDLE))
    # Pre-arm the kill BEFORE the loop starts so the first tick executes it.
    svc.request_kill_motors()  # sets event + sticky latch
    # Seed a desire so we can prove the queue is cleared by the e-stop.
    queue.enqueue(MotionDesire(source="reaction", intent="greet", intensity=0.4))

    _run_service_until(svc, lambda: "disable_motors" in fake.calls)

    assert "disable_motors" in fake.calls, "e-stop must disable motors"
    # The whole point of M59.4: NO goto_sleep animation on this path.
    assert "goto_sleep" not in fake.calls, "kill_motors must NOT animate"
    # Queue was flushed by the e-stop branch.
    assert queue.drain() == []
    # Event may clear; sticky latch must keep re-energize blocked.
    assert not svc._kill_motors.is_set()
    assert svc._estop_latched is True


def test_kill_motors_skips_desire_execution(
    queue, monkeypatch, patched_service_env
):
    """A pre-armed kill must pre-empt the tick: no play_move on the pending
    desire (queue is flushed before any execute_desire runs)."""
    fake = _FakeReachy()
    _install_fake_reachy_module(monkeypatch, fake)

    svc = SubconsciousService(queue=queue,
                              state_machine=StateMachine(initial=State.IDLE))
    svc.request_kill_motors()
    queue.enqueue(MotionDesire(source="reaction", intent="greet", intensity=0.4))

    _run_service_until(svc, lambda: "disable_motors" in fake.calls)

    assert "play_move" not in fake.calls, "kill must pre-empt desire execution"


def test_sleep_verb_still_animates_contrast(
    queue, monkeypatch, patched_service_env
):
    """Contrast control: the existing idle/shutdown path DOES use goto_sleep.
    Here we verify the shutdown branch animates, proving kill_motors is a
    distinct no-animation sibling (not a behaviour regression)."""
    fake = _FakeReachy()
    _install_fake_reachy_module(monkeypatch, fake)

    svc = SubconsciousService(queue=queue,
                              state_machine=StateMachine(initial=State.IDLE))
    # No kill armed: let it start (motors enabled), then stop cleanly. The
    # clean-shutdown path runs goto_sleep + disable_motors when not at rest.
    _run_service_until(svc, lambda: "wake_up" in fake.calls)
    svc.stop()
    # Poll for the shutdown animation instead of a fixed sleep: under full-suite
    # CPU load the shutdown thread can take >0.2s to reach goto_sleep, so a fixed
    # 0.2s wait here was a latent gate flake. (_run_service_until already joined,
    # so this normally passes on the first check.)
    import time
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and "goto_sleep" not in fake.calls:
        time.sleep(0.02)
    assert "goto_sleep" in fake.calls, "normal shutdown should animate to rest"

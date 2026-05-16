"""Contract tests for M8 — Guardian sleep/wake lifecycle.

Uses a fake subconscious + fake conscious-hook so we don't need motors.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

import pytest

from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
    SystemdConsciousHook,
)
from reachy_subconscious_expression_app.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


class RecordingHook(ConsciousHook):
    """For tests — captures start/stop calls."""
    def __init__(self) -> None:
        self.events: list[str] = []
    def start(self) -> None: self.events.append("start")
    def stop(self) -> None: self.events.append("stop")


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


# ---- public sleep/wake API -----------------------------------------------

def test_sleep_transitions_to_sleeping(queue):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    # Stub out _stop_subconscious to avoid spinning a real thread
    g._stop_subconscious = lambda: None
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING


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


def test_wake_when_not_sleeping_is_ignored(queue):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    assert g.wake() is False
    assert g.state.current == State.IDLE


def test_wake_enqueues_greeting_desire(queue):
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    g.wake("mic")
    # Queue file should now contain exactly one desire
    drained = queue.drain()
    assert len(drained) == 1
    assert drained[0].intent == "greet"
    assert drained[0].source == "reaction"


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


def test_wake_event_ignored_when_awake(queue):
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    g._on_wake_event("okay_nabu", 0.95)
    # Stays in IDLE
    assert g.state.current == State.IDLE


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

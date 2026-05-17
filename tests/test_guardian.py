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


def test_wake_from_idle_re_enqueues_greet(queue, tmp_path, monkeypatch):
    """Wake-word fire while already IDLE: re-enqueue greet + start conv +
    touch activity file. State stays IDLE (no transition)."""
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
    # (a) queue has a new greet desire
    drained = queue.drain()
    assert len(drained) == 1
    assert drained[0].intent == "greet"
    assert drained[0].source == "reaction"
    # (b) conscious.start() was called
    assert "start" in hook.events
    # (c) state stays IDLE — no transition
    assert g.state.current == State.IDLE
    # (d) activity file touched
    assert activity_file.exists()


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


# ---- wake-model defaults + env override ----------------------------------

def test_guardian_default_wake_models_is_okay_nabu_pair(queue, monkeypatch):
    """Guardian with no env + no constructor arg → ["okay_nabu", "okay_computer"]."""
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=queue, conscious=RecordingHook())
    assert g.wake_models == ["okay_nabu", "okay_computer"]
    # Back-compat alias still exposes the first model.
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

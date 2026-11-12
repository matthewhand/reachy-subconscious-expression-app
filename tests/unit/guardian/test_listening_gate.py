"""The 'listening' master switch gates the wake-word listener in the guardian.

When listening is OFF the listener stays paused in every state (a true mic-off)
without touching the configured armed-set; when ON, normal state-driven arming
resumes. Covers the two seams: ``_arm_wake_word`` (every re-arm path) and the
per-tick ``_reconcile_listening_gate``.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State, StateMachine,
)
from reachy_subconscious_expression_app.behaviours import listening


class _FakeListener:
    """Minimal stand-in for WakeWordListener: tracks armed state via pause/
    resume, like the real one's M59.7 pause semantics."""

    def __init__(self, armed: bool = True) -> None:
        self._armed = armed

    def is_armed(self) -> bool:
        return self._armed

    def pause(self) -> None:
        self._armed = False

    def resume(self) -> None:
        self._armed = True


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


@pytest.fixture(autouse=True)
def _isolate_listening(tmp_path, monkeypatch):
    # Default-on flag, redirected so the test never touches real state.
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "listening-before-chat")


def _guardian(state, listener, queue):
    g = Guardian(state=StateMachine(initial=state), queue=queue)
    g._listener = listener
    # _publish_state best-effort writes a file; stub it so the gate logic is
    # tested in isolation (state publishing is covered elsewhere).
    g._publish_state = lambda *a, **k: None
    return g


# ---- _arm_wake_word respects the gate (covers every re-arm path) ------------

def test_arm_wake_word_stays_paused_when_listening_off(queue):
    listening.set_enabled(False)
    lst = _FakeListener(armed=False)
    g = _guardian(State.IDLE, lst, queue)
    g._arm_wake_word()
    assert lst.is_armed() is False  # the gate kept it paused


def test_arm_wake_word_stays_paused_when_not_sleeping(queue):
    """Wake-word is Sleep-only — arm while IDLE/Guard/Puppet is a no-op pause."""
    lst = _FakeListener(armed=False)
    g = _guardian(State.IDLE, lst, queue)
    g._arm_wake_word()
    assert lst.is_armed() is False


def test_arm_wake_word_resumes_when_listening_on_and_sleeping(queue):
    lst = _FakeListener(armed=False)
    g = _guardian(State.SLEEPING, lst, queue)
    g._arm_wake_word()
    assert lst.is_armed() is True


def test_arm_wake_word_disarms_when_guarding(queue):
    lst = _FakeListener(armed=True)
    g = _guardian(State.IDLE, lst, queue)
    g._guard_mode_active = True
    g._arm_wake_word()
    assert lst.is_armed() is False


# ---- per-tick reconcile -----------------------------------------------------

def test_reconcile_disarms_when_listening_off(queue):
    listening.set_enabled(False)
    lst = _FakeListener(armed=True)  # was armed (e.g. sitting idle)
    g = _guardian(State.IDLE, lst, queue)
    g._reconcile_listening_gate()
    assert lst.is_armed() is False


def test_reconcile_disarms_even_when_sleeping(queue):
    """Off must also cut a voice-wake from SLEEPING (the mic-driven wake path)."""
    listening.set_enabled(False)
    lst = _FakeListener(armed=True)
    g = _guardian(State.SLEEPING, lst, queue)
    g._reconcile_listening_gate()
    assert lst.is_armed() is False


def test_reconcile_rearms_when_toggled_back_on_while_sleeping(queue):
    lst = _FakeListener(armed=False)  # currently muted
    g = _guardian(State.SLEEPING, lst, queue)
    listening.set_enabled(True)
    g._reconcile_listening_gate()
    assert lst.is_armed() is True


def test_reconcile_does_not_rearm_when_idle(queue):
    """Listening ON while Active/IDLE must not open wake-word (Sleep-only)."""
    lst = _FakeListener(armed=False)
    g = _guardian(State.IDLE, lst, queue)
    listening.set_enabled(True)
    g._reconcile_listening_gate()
    assert lst.is_armed() is False


def test_reconcile_disarms_when_on_but_not_sleeping(queue):
    lst = _FakeListener(armed=True)  # stale arm from previous sleep
    g = _guardian(State.IDLE, lst, queue)
    listening.set_enabled(True)
    g._reconcile_listening_gate()
    assert lst.is_armed() is False


def test_reconcile_noop_when_on_and_already_armed_sleeping(queue):
    lst = _FakeListener(armed=True)
    g = _guardian(State.SLEEPING, lst, queue)
    g._reconcile_listening_gate()
    assert lst.is_armed() is True

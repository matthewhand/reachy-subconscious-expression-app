"""Live conversation forces /listening off and restores the previous flag.

Uses a no-op conscious hook so this never starts HF/TTS or posts /wake.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import listening
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.conscious_hook import ConsciousHook
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State, StateMachine,
)


class _Hook(ConsciousHook):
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


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "listening-before-chat")


def test_start_suspends_listening_stop_restores(queue):
    listening.set_enabled(True)
    hook = _Hook()
    g = Guardian(state=StateMachine(initial=State.IDLE), queue=queue, conscious=hook)
    g._start_conversation(reason="test")
    assert "start" in hook.events
    assert listening.enabled() is False
    assert listening.held_by_conversation() is True
    g._stop_conversation(reason="test")
    assert "stop" in hook.events
    assert listening.enabled() is True
    assert listening.held_by_conversation() is False


def test_start_blocked_does_not_touch_listening(queue):
    listening.set_enabled(True)
    hook = _Hook()
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=queue, conscious=hook)
    g._start_conversation(reason="test-sleep")
    assert "start" not in hook.events
    assert listening.enabled() is True
    assert listening.held_by_conversation() is False

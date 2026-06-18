"""M62 — ConvMovementBridge: conv expression calls -> desires, no motors."""

from __future__ import annotations

from unittest.mock import MagicMock

from reachy_subconscious_expression_app.conscious.movement_bridge import (
    ConvMovementBridge,
    _name_to_intent,
)
from reachy_subconscious_expression_app.core.schema import MotionDesire


class _Emotion:
    def __init__(self, emotion_name: str) -> None:
        self.emotion_name = emotion_name


class _Dance:
    def __init__(self, move_name: str) -> None:
        self.move_name = move_name


class _Goto:
    """A precise head goto — no name attribute, must be dropped."""


def _bridge_with_capture():
    q = MagicMock()
    captured: list[MotionDesire] = []
    q.enqueue.side_effect = lambda d: captured.append(d) or {"queued": True}
    return ConvMovementBridge(queue=q), q, captured


def test_emotion_move_is_bridged_to_a_desire():
    bridge, q, captured = _bridge_with_capture()
    bridge.queue_move(_Emotion("happy_dance"))
    assert q.enqueue.call_count == 1
    assert bridge.bridged == 1 and bridge.dropped == 0
    d = captured[0]
    assert isinstance(d, MotionDesire)
    assert d.source == "tool_call"
    assert d.intent == "amused"  # "happy" keyword
    assert d.prosody == "energetic"


def test_dance_move_is_bridged_via_move_name():
    bridge, q, captured = _bridge_with_capture()
    bridge.queue_move(_Dance("groove_left"))
    assert q.enqueue.call_count == 1
    assert captured[0].intent == "amused"
    assert captured[0].prosody == "energetic"


def test_goto_without_name_is_dropped_not_enqueued():
    bridge, q, _ = _bridge_with_capture()
    bridge.queue_move(_Goto())
    q.enqueue.assert_not_called()
    assert bridge.bridged == 0 and bridge.dropped == 1


def test_unknown_emotion_falls_back_to_acknowledge_calm():
    bridge, q, captured = _bridge_with_capture()
    bridge.queue_move(_Emotion("zorblax_qux"))
    assert captured[0].intent == "acknowledge"
    assert captured[0].prosody == "calm"


def test_enqueue_failure_is_swallowed_and_counted():
    q = MagicMock()
    q.enqueue.side_effect = RuntimeError("queue down")
    bridge = ConvMovementBridge(queue=q)
    # Must NOT raise into the conv handler.
    bridge.queue_move(_Emotion("greet_wave"))
    assert bridge.bridged == 0 and bridge.dropped == 1


def test_noop_methods_never_enqueue_or_raise():
    bridge, q, _ = _bridge_with_capture()
    bridge.set_listening(True)
    bridge.set_listening(False)
    bridge.set_moving_state(1.5)
    bridge.set_speech_offsets(0.1, 0.2)
    bridge.clear_move_queue()
    bridge.start()
    bridge.stop()
    q.enqueue.assert_not_called()


def test_is_idle_is_always_true():
    bridge, _, _ = _bridge_with_capture()
    assert bridge.is_idle() is True


def test_name_mapping_buckets():
    assert _name_to_intent("hello_there")[0] == "greet"
    assert _name_to_intent("very_curious_tilt") == ("curious", "calm")
    assert _name_to_intent("surprise_jump") == ("alert", "serious")
    assert _name_to_intent("nod_yes") == ("acknowledge", "warm")
    assert _name_to_intent("shake_no") == ("decline", "serious")
    assert _name_to_intent("") == ("acknowledge", "calm")


# ---- conversation-activity heartbeat (M62) --------------------------------

import reachy_subconscious_expression_app.conscious.conv_activity as _ca


def test_set_listening_stamps_conversation_activity(tmp_path, monkeypatch):
    """A user-speech VAD edge must mark the conversation live so the motor
    owner won't nap mid-chat — even though it commands no motion."""
    monkeypatch.setattr(_ca, "CONV_ACTIVITY_FILE", tmp_path / "conv-activity.ts")
    assert _ca.conversation_activity_age_s() == float("inf")
    bridge, q, _ = _bridge_with_capture()
    bridge.set_listening(True)
    assert _ca.conversation_activity_age_s() < 2.0
    q.enqueue.assert_not_called()  # still a motion no-op


def test_queue_move_stamps_conversation_activity(tmp_path, monkeypatch):
    monkeypatch.setattr(_ca, "CONV_ACTIVITY_FILE", tmp_path / "conv-activity.ts")
    bridge, _, _ = _bridge_with_capture()
    bridge.queue_move(_Emotion("greet_wave"))
    assert _ca.conversation_activity_age_s() < 2.0

"""Contract tests for M9 — Expression LLM gating + JSON parsing."""

from __future__ import annotations

import time

import pytest

from reachy_subconscious_expression_app.queue import DesiresQueue
from reachy_subconscious_expression_app.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious.expression_llm import (
    ExpressionLLM,
    parse_llm_json_to_desire,
)
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


# ---- parse_llm_json_to_desire --------------------------------------------

def test_parse_valid_json_returns_desire():
    payload = '{"intent": "amused", "prosody": "energetic", "intensity": 0.6}'
    d = parse_llm_json_to_desire(payload)
    assert d is not None
    assert d.intent == "amused"
    assert d.source == "ambient"  # patched if missing


def test_parse_invalid_json_returns_none():
    assert parse_llm_json_to_desire("not json {") is None


def test_parse_schema_violation_returns_none():
    payload = '{"intent": "not_a_real_intent"}'
    assert parse_llm_json_to_desire(payload) is None


def test_parse_calm_quiet_signal():
    """The express prompt instructs: {'intent': 'calm', 'intensity': 0.0} for quiet."""
    payload = '{"intent": "calm", "intensity": 0.0}'
    d = parse_llm_json_to_desire(payload)
    assert d is not None
    assert d.intent == "calm"
    assert d.intensity == 0.0


# ---- gating --------------------------------------------------------------

def test_gate_closed_when_idle(queue):
    sm = StateMachine(initial=State.IDLE)
    ex = ExpressionLLM(state=sm, queue=queue)
    assert ex.is_gated_open() is False


def test_gate_closed_when_sleeping(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.SLEEPING)
    ex = ExpressionLLM(state=sm, queue=queue)
    assert ex.is_gated_open() is False


def test_gate_open_when_speaking(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=0, t_throttle_s=0)
    assert ex.is_gated_open() is True


def test_gate_throttle_blocks_rapid_calls(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=0, t_throttle_s=10)
    # First call sets _last_call_ts
    ex._last_call_ts = time.monotonic()
    assert ex.is_gated_open() is False  # throttled


def test_gate_quiet_blocks_after_explicit_desire(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=10, t_throttle_s=0)
    ex.note_explicit_desire_enqueued()
    assert ex.is_gated_open() is False


# ---- step() end-to-end ---------------------------------------------------

def test_step_with_no_llm_response_enqueues_nothing(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=0, t_throttle_s=0)
    # default llm is noop
    result = ex.step()
    assert result is None
    assert queue.drain() == []


def test_step_with_llm_enqueues_ambient_desire(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)

    def fake_llm(history, prompt):
        return MotionDesire(source="ambient", intent="amused", intensity=0.5)

    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=0, t_throttle_s=0,
                       llm=fake_llm)
    result = ex.step()
    assert result is not None
    drained = queue.drain()
    assert len(drained) == 1
    assert drained[0].source == "ambient"
    assert drained[0].intent == "amused"


def test_step_gated_closed_returns_immediately(queue):
    sm = StateMachine(initial=State.IDLE)  # not speaking/thinking

    def llm(history, prompt):
        raise RuntimeError("should not be called")

    ex = ExpressionLLM(state=sm, queue=queue, llm=llm)
    assert ex.step() is None  # no exception


def test_step_swallows_llm_exception(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)

    def bad_llm(history, prompt):
        raise RuntimeError("simulated failure")

    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=0, t_throttle_s=0, llm=bad_llm)
    assert ex.step() is None  # caller does not see the exception


def test_step_overrides_source_to_ambient(queue):
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)

    def fake(history, prompt):
        return MotionDesire(source="tool_call", intent="amused")  # wrong source

    ex = ExpressionLLM(state=sm, queue=queue, t_quiet_s=0, t_throttle_s=0, llm=fake)
    ex.step()
    drained = queue.drain()
    assert drained[0].source == "ambient"

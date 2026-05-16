"""Contract tests for M6 — state machine, SDK limits, motion executor."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.primitives import Primitive, PrimitiveRegistry
from reachy_subconscious_expression_app.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious.motion_executor import (
    _resolve_primitive,
    execute_desire,
)
from reachy_subconscious_expression_app.subconscious.sdk_limits import (
    BODY_HEAD_YAW_DELTA_MAX,
    HEAD_PITCH_MAX,
    HEAD_YAW_MAX,
    clamp_pose,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
    VALID_TRANSITIONS,
)


# ---- state machine -------------------------------------------------------

def test_state_machine_starts_in_initial():
    sm = StateMachine(initial=State.IDLE)
    assert sm.current == State.IDLE


def test_valid_transition_succeeds():
    sm = StateMachine(initial=State.IDLE)
    assert sm.transition(State.LISTENING, reason="vad") is True
    assert sm.current == State.LISTENING


def test_invalid_transition_rejected():
    sm = StateMachine(initial=State.SLEEPING)
    # SLEEPING -> SPEAKING is not valid (must go through IDLE)
    assert sm.transition(State.SPEAKING) is False
    assert sm.current == State.SLEEPING


def test_self_transition_is_noop_but_succeeds():
    sm = StateMachine(initial=State.IDLE)
    assert sm.transition(State.IDLE) is True
    assert sm.current == State.IDLE


def test_sleeping_only_exits_to_idle():
    """The whole point of SLEEPING is that wake-event lands you in IDLE first."""
    assert VALID_TRANSITIONS[State.SLEEPING] == {State.IDLE}


def test_history_is_recorded():
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING, reason="vad-up")
    sm.transition(State.THINKING, reason="utterance-end")
    sm.transition(State.SPEAKING, reason="llm-stream-start")
    h = sm.history(10)
    assert len(h) == 3
    assert h[-1]["to"] == "SPEAKING"
    assert h[-1]["reason"] == "llm-stream-start"


def test_listeners_called_on_transition():
    sm = StateMachine(initial=State.IDLE)
    calls = []
    sm.on_change(lambda f, t: calls.append((f, t)))
    sm.transition(State.LISTENING)
    assert calls == [(State.IDLE, State.LISTENING)]


def test_listener_exception_does_not_break_transition():
    sm = StateMachine(initial=State.IDLE)
    sm.on_change(lambda f, t: 1/0)
    assert sm.transition(State.LISTENING) is True


# ---- SDK limits ----------------------------------------------------------

def test_clamp_within_limits_is_identity():
    r = clamp_pose(body_yaw=10, head_yaw=20, head_pitch=10, head_roll=-5)
    assert r.body_yaw == 10
    assert r.head_yaw == 20
    assert r.clamped == []


def test_clamp_head_pitch_exceeds_max():
    r = clamp_pose(body_yaw=0, head_yaw=0, head_pitch=60, head_roll=0)
    assert r.head_pitch == HEAD_PITCH_MAX
    assert any("head_pitch" in e for e in r.clamped)


def test_clamp_combined_delta_pulls_head_back():
    # body_yaw=0, head_yaw=65 → delta=65 (at limit, ok)
    # body_yaw=0, head_yaw exceeding → clamp first to 65 by axis, then combined ok
    # but if body_yaw=-50, head_yaw=60 (axis-valid) → delta=110 > 65 → clamp head_yaw
    r = clamp_pose(body_yaw=-50, head_yaw=60, head_pitch=0, head_roll=0)
    assert r.head_yaw - r.body_yaw <= BODY_HEAD_YAW_DELTA_MAX + 0.001
    assert any("combined" in e for e in r.clamped)


def test_clamp_head_yaw_axis_limit():
    r = clamp_pose(body_yaw=0, head_yaw=100, head_pitch=0, head_roll=0)
    assert r.head_yaw == HEAD_YAW_MAX


# ---- motion executor -----------------------------------------------------

def _stub_registry(dances=None, emotions=None):
    return PrimitiveRegistry(
        dances={n: Primitive("dance", n, "", 3.0) for n in (dances or [])},
        emotions={n: Primitive("emotion", n, "", 2.0) for n in (emotions or [])},
    )


def test_resolve_uses_explicit_primitive_first():
    reg = _stub_registry(dances=["simple_nod"])
    d = MotionDesire(source="tool_call", intent="amused", primitives=["simple_nod"])
    name, kind = _resolve_primitive(d, reg)
    assert name == "simple_nod"
    assert kind == "dance"


def test_resolve_falls_back_to_intent_when_explicit_missing():
    reg = _stub_registry(emotions=["welcoming1"])
    d = MotionDesire(source="tool_call", intent="greet")
    name, kind = _resolve_primitive(d, reg)
    assert name == "welcoming1"
    assert kind == "emotion"


def test_resolve_skips_unknown_explicit_falls_through_to_intent():
    reg = _stub_registry(emotions=["welcoming1"])
    d = MotionDesire(source="tool_call", intent="greet",
                     primitives=["nonsense_primitive"])
    name, kind = _resolve_primitive(d, reg)
    assert name == "welcoming1"


def test_execute_desire_skips_sleep_sentinel():
    """The calm/0.0 sentinel from sleep_tool should not trigger motion."""
    reg = _stub_registry(emotions=["serenity1"])
    fake = MagicMock()
    d = MotionDesire(source="tool_call", intent="calm", intensity=0.0)
    plan = execute_desire(d, fake, reg)
    assert plan is None
    fake.play_move.assert_not_called()


def test_execute_desire_drops_when_no_primitive_available():
    reg = _stub_registry()  # empty
    fake = MagicMock()
    d = MotionDesire(source="tool_call", intent="amused", intensity=0.5)
    plan = execute_desire(d, fake, reg)
    assert plan is None
    fake.play_move.assert_not_called()


def test_execute_desire_resilient_to_play_move_failure():
    """If play_move raises, the executor swallows + logs, returns None."""
    reg = _stub_registry(emotions=["welcoming1"])
    fake = MagicMock()
    fake.play_move.side_effect = RuntimeError("motor offline")
    # We need build_move not to fail; force the primitives path via mocking.
    # Simpler: just verify the *call* into the executor doesn't propagate.
    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    # build_move will try to load RecordedMoves which may or may not be available;
    # if it does, fake.play_move raises and execute_desire returns None;
    # if it doesn't, _resolve gets None and we also return None. Either way:
    plan = execute_desire(d, fake, reg)
    assert plan is None


# ---- M12 START_ASLEEP flag -----------------------------------------------


def test_start_asleep_env_var_parsing(monkeypatch):
    """Standard truthy/falsy parsing for the M12 start-asleep flag."""
    import importlib
    import reachy_subconscious_expression_app.subconscious.service as svc_mod

    for truthy in ("1", "true", "yes", "on", "TRUE"):
        monkeypatch.setenv("REACHY_START_ASLEEP", truthy)
        importlib.reload(svc_mod)
        assert svc_mod.START_ASLEEP is True, f"value {truthy!r} should be truthy"

    for falsy in ("0", "false", "no", "off", "", "anything-else"):
        monkeypatch.setenv("REACHY_START_ASLEEP", falsy)
        importlib.reload(svc_mod)
        assert svc_mod.START_ASLEEP is False, f"value {falsy!r} should be falsy"

    monkeypatch.delenv("REACHY_START_ASLEEP", raising=False)
    importlib.reload(svc_mod)
    assert svc_mod.START_ASLEEP is False  # default off

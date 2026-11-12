"""think_head goes through the subconscious writer as one interpolated goto."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.expression import think_cue as tc
from reachy_subconscious_expression_app.expression.primitives import Primitive, PrimitiveRegistry
from reachy_subconscious_expression_app.subconscious.motion_executor import execute_desire


@pytest.fixture(autouse=True)
def _reset():
    tc.reset_for_tests()
    yield
    tc.reset_for_tests()


def _registry():
    return PrimitiveRegistry(
        dances={},
        emotions={"curious1": Primitive("emotion", "curious1", "", 1.0)},
    )


def test_think_head_issues_single_eased_goto_without_antennas(monkeypatch):
    reachy = MagicMock()
    pose = object()
    monkeypatch.setattr(tc, "build_head_matrix", lambda **k: pose)
    target = tc.head_target_for("tilt_left", "enter")
    tc._set_pending_head_target(target)
    desire = MotionDesire(
        source="reaction",
        intent="curious",
        primitives=[tc.THINK_HEAD_PRIMITIVE],
        duration_hint_s=target.duration_s,
        intensity=0.3,
    )
    execute_desire(desire, reachy, _registry())
    assert reachy.goto_target.call_count == 1
    kw = reachy.goto_target.call_args.kwargs
    assert kw["head"] is pose
    assert tc.GOTO_MIN_S <= kw["duration"] <= tc.GOTO_MAX_S
    assert kw.get("body_yaw") is None
    assert "antennas" not in kw
    assert tc.pending_head_target() is None


def test_think_head_leave_uses_neutral_and_still_omits_antennas(monkeypatch):
    reachy = MagicMock()
    captured = []

    def _build(**k):
        captured.append(k)
        return {"pose": k}

    monkeypatch.setattr(tc, "build_head_matrix", _build)
    leave = tc.head_target_for("glance_aside", "leave")
    tc._set_pending_head_target(leave)
    execute_desire(
        MotionDesire(
            source="reaction",
            intent="curious",
            primitives=[tc.THINK_HEAD_PRIMITIVE],
            duration_hint_s=leave.duration_s,
        ),
        reachy,
        _registry(),
    )
    assert captured and captured[0]["roll"] == 0.0
    assert captured[0]["pitch"] == 0.0
    assert captured[0]["yaw"] == 0.0
    assert "antennas" not in reachy.goto_target.call_args.kwargs


def test_think_head_writes_motor_wake_when_resting(monkeypatch):
    from reachy_subconscious_expression_app.subconscious import motor_state

    woke = []
    writes = []
    monkeypatch.setattr(tc, "build_head_matrix", lambda **k: object())
    monkeypatch.setattr(motor_state, "write_motor_wake",
                        lambda **k: writes.append(k) or True)
    target = tc.head_target_for("tiny_nod", "enter")
    tc._set_pending_head_target(target)
    execute_desire(
        MotionDesire(
            source="reaction",
            intent="curious",
            primitives=[tc.THINK_HEAD_PRIMITIVE],
            duration_hint_s=target.duration_s,
        ),
        MagicMock(),
        _registry(),
        wake_motors_fn=lambda: woke.append(True),
        motors_at_rest=True,
        queue_depth=2,
    )
    assert woke == [True]
    assert writes and writes[0]["queue_depth"] == 2


def test_think_head_does_not_raise_update_frequency():
    assert tc.WRITER_NAME == "desires_queue"
    enter = tc.head_target_for("tilt_right", "enter")
    assert enter.duration_s >= 0.6
    # A single goto interpolates; callers must not tick faster than the writer.
    assert not hasattr(tc, "tick_head") or tc.tick_head is None

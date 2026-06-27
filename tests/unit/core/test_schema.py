"""Contract tests for M3 — MotionDesire / MotionPlan."""

from __future__ import annotations

import json
from datetime import datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from reachy_subconscious_expression_app.core.schema import (
    MotionDesire,
    MotionDesireContext,
    MotionPlan,
    desire_to_plan,
)


# ----------- MotionDesire ---------------------------------------------------

def test_minimal_desire_constructs_with_defaults():
    d = MotionDesire(source="tool_call", intent="amused")
    assert isinstance(d.id, UUID)
    assert isinstance(d.timestamp, datetime)
    assert d.prosody == "calm"
    assert d.primitives == []
    assert d.intensity == 0.5
    assert d.duration_hint_s == 2.0
    assert d.interruptible is True
    assert d.context is None


def test_full_desire_round_trips_through_json():
    src_d = MotionDesire(
        source="reaction", intent="curious", prosody="warm",
        primitives=["pendulum_swing"], intensity=0.8,
        duration_hint_s=3.5, interruptible=False,
        context=MotionDesireContext(tool_call_id="abc", last_user_utterance="hi"),
    )
    payload = src_d.model_dump_json()
    parsed = MotionDesire.model_validate_json(payload)
    assert parsed.id == src_d.id
    assert parsed.intensity == 0.8
    assert parsed.context is not None
    assert parsed.context.tool_call_id == "abc"


@pytest.mark.parametrize("intent", [
    "acknowledge", "answer", "greet", "decline", "clarify",
    "alert", "amused", "curious", "calm",
])
def test_all_documented_intents_validate(intent):
    # Each documented intent constructs AND round-trips onto the field unchanged
    # (a Literal/enum regression would either reject a valid intent or coerce it).
    assert MotionDesire(source="tool_call", intent=intent).intent == intent


def test_invalid_intent_rejected():
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="not_a_real_intent")


def test_invalid_source_rejected():
    with pytest.raises(ValidationError):
        MotionDesire(source="cosmic", intent="amused")


def test_intensity_must_be_unit_interval():
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="amused", intensity=1.5)
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="amused", intensity=-0.1)


def test_duration_hint_clamped():
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="amused", duration_hint_s=10)
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="amused", duration_hint_s=-1)


def test_blank_primitive_name_rejected():
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="amused", primitives=[""])
    with pytest.raises(ValidationError):
        MotionDesire(source="tool_call", intent="amused", primitives=["   "])


def test_extra_fields_forbidden():
    """Unknown fields are a programming error, not a soft warning."""
    with pytest.raises(ValidationError):
        MotionDesire.model_validate({
            "source": "tool_call", "intent": "amused",
            "secret_field": "boom",
        })


def test_context_extra_fields_forbidden():
    with pytest.raises(ValidationError):
        MotionDesireContext(unknown=1)


# ----------- MotionPlan -----------------------------------------------------

def test_plan_requires_primitive_and_duration():
    with pytest.raises(ValidationError):
        MotionPlan(intensity=0.5, duration_s=1.0)  # missing primitive_name
    with pytest.raises(ValidationError):
        MotionPlan(primitive_name="simple_nod", intensity=0.5)  # missing duration_s


def test_plan_intensity_unit_interval():
    with pytest.raises(ValidationError):
        MotionPlan(primitive_name="simple_nod", intensity=1.1, duration_s=1.0)


def test_plan_duration_positive_and_bounded():
    with pytest.raises(ValidationError):
        MotionPlan(primitive_name="simple_nod", intensity=0.5, duration_s=0)
    with pytest.raises(ValidationError):
        MotionPlan(primitive_name="simple_nod", intensity=0.5, duration_s=31)


def test_plan_primitive_name_non_empty():
    with pytest.raises(ValidationError):
        MotionPlan(primitive_name="   ", intensity=0.5, duration_s=1.0)


# ----------- desire_to_plan -------------------------------------------------

def test_desire_to_plan_carries_intensity_and_interruptibility():
    d = MotionDesire(source="tool_call", intent="amused",
                     intensity=0.7, interruptible=False)
    p = desire_to_plan(d, chosen_primitive="laughing1", duration_s=2.5)
    assert p.primitive_name == "laughing1"
    assert p.intensity == 0.7
    assert p.interruptible is False
    assert p.duration_s == 2.5
    assert p.source_desire_id == d.id


def test_desire_to_plan_rejects_bad_duration():
    d = MotionDesire(source="tool_call", intent="amused")
    with pytest.raises(ValidationError):
        desire_to_plan(d, chosen_primitive="laughing1", duration_s=-1.0)

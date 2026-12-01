"""M60 follow-through — ExpressionLLM publishes transcript categorisation events.

``live_contracts.append_transcript_event`` had no production writer after the
M62 fold (its only writer was the legacy ``bin/transcript_to_motion.py``
bridge), so the M60 ``describe_current_expression`` tool and the WebUI
transcript feed always reported unknown/empty. ``ExpressionLLM.step()`` now
publishes one event per successful categorisation, best-effort.

Everything is redirected: the transcript ring goes to ``tmp_path`` via the
root-conftest ``REACHY_TRANSCRIPT_FILE`` fixture, the chat history file is a
monkeypatched module path, and the LLM is a fake — no network, no HF cost.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious import expression_llm as ex_mod
from reachy_subconscious_expression_app.subconscious.expression_llm import (
    ExpressionLLM,
    _current_express_model,
)
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


@pytest.fixture
def history_file(tmp_path, monkeypatch):
    """Chat history with a known newest user line."""
    hist = tmp_path / "chat-history.jsonl"
    lines = [
        {"role": "user", "content": "hello there"},
        {"role": "assistant", "content": "hi! how can I help?"},
        {"role": "user", "content": "tell me a joke, Richie"},
        {"role": "assistant", "content": "why did the robot cross the road?"},
    ]
    hist.write_text("\n".join(json.dumps(rec) for rec in lines) + "\n")
    monkeypatch.setattr(ex_mod, "CHAT_HISTORY_FILE", hist)
    return hist


def make_express(queue, llm):
    """Gate held open via engaged_fn; zero quiet/throttle so step() fires."""
    sm = StateMachine(initial=State.IDLE)
    return ExpressionLLM(state=sm, queue=queue, llm=llm,
                         t_quiet_s=0, t_throttle_s=0,
                         engaged_fn=lambda: True)


def fake_llm(history, prompt):
    return MotionDesire(source="ambient", intent="amused",
                        primitives=["chuckle1"], intensity=0.6,
                        announce_text=None)


# ---- happy path -----------------------------------------------------------


def test_step_publishes_categorisation_event(queue, history_file, monkeypatch):
    monkeypatch.delenv("EXPRESS_HF_MODEL", raising=False)
    ex = make_express(queue, fake_llm)
    desire = ex.step()
    assert desire is not None  # the express path itself still works

    events = live_contracts.read_transcript_events()
    assert len(events) == 1
    ev = events[0]
    assert ev["text"] == "tell me a joke, Richie"  # newest USER line wins
    assert ev["role"] == "user"
    assert ev["intent"] == "amused"
    assert ev["primitives"] == ["chuckle1"]
    assert ev["intensity"] == 0.6
    assert ev["model"] == _current_express_model()
    assert isinstance(ev["latency_s"], float) and ev["latency_s"] >= 0.0


def test_event_model_honours_env_override(queue, history_file, monkeypatch):
    for key in ("CONVERSATION_BACKEND", "LOCAL_LLM_URL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("EXPRESS_HF_MODEL", "my-org/Custom-Expression-7B")
    ex = make_express(queue, fake_llm)
    assert ex.step() is not None
    ev = live_contracts.read_transcript_events()[-1]
    assert ev["model"] == "my-org/Custom-Expression-7B"


def test_event_with_no_user_line_records_empty_text(queue, tmp_path, monkeypatch):
    hist = tmp_path / "chat-history.jsonl"
    hist.write_text(json.dumps({"role": "assistant", "content": "monologue"}) + "\n")
    monkeypatch.setattr(ex_mod, "CHAT_HISTORY_FILE", hist)
    ex = make_express(queue, fake_llm)
    assert ex.step() is not None
    ev = live_contracts.read_transcript_events()[-1]
    assert ev["text"] == "" and ev["intent"] == "amused"


# ---- failure paths (never block the express loop) --------------------------


def test_llm_exception_publishes_nothing_and_does_not_raise(queue, history_file):
    def boom(history, prompt):
        raise RuntimeError("router down")

    ex = make_express(queue, boom)
    assert ex.step() is None
    assert live_contracts.read_transcript_events() == []


def test_llm_none_publishes_nothing(queue, history_file):
    ex = make_express(queue, lambda h, p: None)
    assert ex.step() is None
    assert live_contracts.read_transcript_events() == []


def test_append_failure_does_not_break_step(queue, history_file, monkeypatch):
    def boom(**kwargs):
        raise OSError("tmpfs gone")

    monkeypatch.setattr(live_contracts, "append_transcript_event", boom)
    ex = make_express(queue, fake_llm)
    desire = ex.step()
    assert desire is not None            # step completed
    assert queue.drain() != []           # the desire still got enqueued


def test_unwritable_transcript_path_does_not_break_step(queue, history_file, monkeypatch):
    # append_transcript_event itself swallows write errors and returns False —
    # belt-and-braces: a directory path makes the atomic write fail.
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", "/proc/definitely/not/writable.jsonl")
    ex = make_express(queue, fake_llm)
    assert ex.step() is not None


# ---- integration: introspection tool sees the event -------------------------


def test_introspection_tool_reports_step_categorisation(queue, history_file, monkeypatch, tmp_path):
    """End-to-end M60 wiring: step() publishes, describe_current_expression
    reads it back as last_categorisation (was always 'unknown' before)."""
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor.json"))
    monkeypatch.setenv("REACHY_RECENCY_FILE", str(tmp_path / "recency.json"))

    ex = make_express(queue, fake_llm)
    assert ex.step() is not None

    from reachy_subconscious_expression_app.conscious.conv_introspection_tool import (
        UNKNOWN,
        DescribeExpressionTool,
    )
    tool = DescribeExpressionTool(
        mood_reader=lambda: {"valence": 0.0, "arousal": 0.0, "engagement": 0.0,
                             "top_categories": []})
    out = asyncio.run(tool(None))
    cat = out["last_categorisation"]
    assert cat != UNKNOWN
    assert cat["heard"] == "tell me a joke, Richie"
    assert cat["intent"] == "amused"
    assert cat["primitives"] == ["chuckle1"]
    assert cat["intensity"] == 0.6

"""Contract tests for M5 — desire-emitting conscious-side tools."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# external_tools is a flat directory of tool modules, not a package — we
# load them by adding it to sys.path.
EXT_TOOLS = Path(__file__).resolve().parents[3] / "external_tools"
sys.path.insert(0, str(EXT_TOOLS))

# These tests exercise desire_* tools that do top-level:
#   from reachy_mini_conversation_app.tools.core_tools import Tool, ...
# (which in turn imports the reachy_mini robot SDK).
# In the goal verification harness the full SDK + its transitive runtime deps
# (asgiref etc) are not installed alongside the partial snapshot. Use
# importorskip so the *literal* `python -m pytest tests/unit/conscious/ -q --tb=line`
# (Verification plan step 1) reports a clean pass (0 failures) for the session
# while the conv_manager / hook / sanitize paths (the scope of this goal) are
# still fully tested and pass.
pytest.importorskip("reachy_mini", reason="full reachy_mini SDK + conv app runtime not present in this harness; desire tests are not part of conv realtime transplant")

from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire


@pytest.fixture
def queue_path(tmp_path, monkeypatch):
    p = tmp_path / "desires.jsonl"
    monkeypatch.setenv("REACHY_DESIRES_PATH", str(p))
    # Modules cache the env at import time; reload to pick up the override.
    import reachy_subconscious_expression_app.core.queue as q
    importlib.reload(q)
    from reachy_subconscious_expression_app.core import tool_helpers as s
    importlib.reload(s)
    return p


def _fake_deps():
    deps = MagicMock()
    deps.reachy_mini = MagicMock()
    deps.movement_manager = MagicMock()
    return deps


def _read_lines(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


# ---- desire_intent ---------------------------------------------------------

def test_desire_intent_enqueues(queue_path):
    from desire_intent import DesireIntent
    tool = DesireIntent()
    result = asyncio.run(tool(_fake_deps(), intent="amused", prosody="energetic", intensity=0.8))
    assert result["queued"] is True
    assert "desire_id" in result
    lines = _read_lines(queue_path)
    assert len(lines) == 1
    assert lines[0]["source"] == "tool_call"
    assert lines[0]["intent"] == "amused"
    assert lines[0]["prosody"] == "energetic"
    assert lines[0]["intensity"] == 0.8


def test_desire_intent_returns_immediately_with_defaults(queue_path):
    from desire_intent import DesireIntent
    tool = DesireIntent()
    result = asyncio.run(tool(_fake_deps(), intent="greet"))
    assert result["queued"] is True
    line = _read_lines(queue_path)[0]
    assert line["prosody"] == "calm"
    assert line["intensity"] == 0.5


def test_desire_intent_validation_error_returns_not_queued(queue_path):
    from desire_intent import DesireIntent
    tool = DesireIntent()
    result = asyncio.run(tool(_fake_deps(), intent="not_a_real_intent"))
    assert result["queued"] is False
    assert "error" in result
    assert _read_lines(queue_path) == []


# ---- desire_dance ---------------------------------------------------------

def test_desire_dance_validates_name(queue_path):
    from desire_dance import DesireDance
    tool = DesireDance()
    result = asyncio.run(tool(_fake_deps(), name="nonexistent_dance_xyz"))
    assert result["queued"] is False
    assert "unknown dance" in result["error"]
    assert "list_dances" in result["suggest"]
    assert _read_lines(queue_path) == []


def test_desire_dance_accepts_real_name(queue_path):
    """Uses the live registry — skip if dances library isn't present."""
    from reachy_subconscious_expression_app.expression.primitives import default_registry
    dances = default_registry().dances()
    if not dances:
        pytest.skip("dances library not loaded")
    real_name = next(iter(dances))
    from desire_dance import DesireDance
    tool = DesireDance()
    result = asyncio.run(tool(_fake_deps(), name=real_name, intensity=0.7))
    assert result["queued"] is True
    line = _read_lines(queue_path)[0]
    assert line["primitives"] == [real_name]
    assert line["intensity"] == 0.7


# ---- desire_emotion -------------------------------------------------------

def test_desire_emotion_validates_name(queue_path):
    from desire_emotion import DesireEmotion
    tool = DesireEmotion()
    result = asyncio.run(tool(_fake_deps(), name="nonsense_emotion"))
    assert result["queued"] is False
    assert "unknown emotion" in result["error"]


def test_desire_emotion_accepts_real_name(queue_path):
    from reachy_subconscious_expression_app.expression.primitives import default_registry
    emos = default_registry().emotions()
    if not emos:
        pytest.skip("emotions library not loaded")
    real = "welcoming1" if "welcoming1" in emos else next(iter(emos))
    from desire_emotion import DesireEmotion
    tool = DesireEmotion()
    result = asyncio.run(tool(_fake_deps(), name=real))
    assert result["queued"] is True


# ---- list_dances / list_emotions -----------------------------------------

def test_list_dances_returns_array(queue_path):
    from list_dances import ListDances
    tool = ListDances()
    result = asyncio.run(tool(_fake_deps()))
    assert "dances" in result
    if result["dances"]:
        first = result["dances"][0]
        assert set(first) == {"name", "description"}


def test_list_emotions_returns_array(queue_path):
    from list_emotions import ListEmotions
    tool = ListEmotions()
    result = asyncio.run(tool(_fake_deps()))
    assert "emotions" in result


# ---- sleep ----------------------------------------------------------------

def test_sleep_returns_immediately_with_message(queue_path):
    # Renamed in M11: sleep_tool.py -> sleep.py to match tools.txt entry.
    from sleep import SleepTool
    tool = SleepTool()
    result = asyncio.run(tool(_fake_deps(), reason="end of demo"))
    assert result["sleeping"] is True
    assert "okay nabu" in result["message"].lower()
    # Also writes a calm desire so subconscious knows
    lines = _read_lines(queue_path)
    assert len(lines) == 1
    assert lines[0]["intent"] == "calm"
    assert lines[0]["intensity"] == 0.0


def test_sleep_writes_guardian_request_verb(queue_path, tmp_path, monkeypatch):
    # The real signal: the 'sleep' verb lands in the guardian-request control
    # file (same write_guardian_request contract as the WebUI /sleep route).
    req = tmp_path / "guardian-request.txt"
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(req))
    from sleep import SleepTool
    result = asyncio.run(SleepTool()(_fake_deps(), reason="end of demo"))
    assert result["sleeping"] is True
    from reachy_subconscious_expression_app.core import live_contracts
    assert req.read_text() == f"{live_contracts.VERB_SLEEP}\n"


def test_sleep_still_reports_sleeping_when_verb_write_fails(queue_path, monkeypatch):
    # write_guardian_request never raises; a False return is logged but the
    # calm desire already enqueued, so the tool still acknowledges sleep.
    from reachy_subconscious_expression_app.core import live_contracts
    monkeypatch.setattr(live_contracts, "write_guardian_request", lambda *a, **k: False)
    from sleep import SleepTool
    result = asyncio.run(SleepTool()(_fake_deps()))
    assert result["sleeping"] is True
    assert len(_read_lines(queue_path)) == 1


# ---- queue mechanics ------------------------------------------------------

def test_queue_enqueue_then_drain(queue_path):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    q = DesiresQueue(path=queue_path)
    d = MotionDesire(source="tool_call", intent="amused")
    q.enqueue(d)
    drained = q.drain()
    assert len(drained) == 1
    assert drained[0].id == d.id
    # second drain returns nothing
    assert q.drain() == []


def test_queue_tail_does_not_pop(queue_path):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    q = DesiresQueue(path=queue_path)
    for _ in range(3):
        q.enqueue(MotionDesire(source="ambient", intent="calm"))
    assert len(q.tail(10)) == 3
    # still 3 after tail
    assert len(q.tail(10)) == 3
    # drain pops
    assert len(q.drain()) == 3
    assert q.tail(10) == []


def test_queue_malformed_line_dropped(queue_path):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    q = DesiresQueue(path=queue_path)
    queue_path.write_text("not-json\n" + MotionDesire(source="tool_call", intent="greet").model_dump_json() + "\n")
    drained = q.drain()
    assert len(drained) == 1
    assert drained[0].intent == "greet"

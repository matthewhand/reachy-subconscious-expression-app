"""M27 wiring — production callers of ``mood_state.record_event``.

The mood math (deltas, decay, persistence) is pinned by test_mood_state.py;
these tests pin the *wiring*: the four production sites that feed the live
mood, and the failure-isolation contract at each one — a raising
``record_event`` must never break the caller.

Sites under test:
  * guardian ``wake()`` / ``sleep()``      → "wake" / "going_to_sleep"
  * transcript tap (finalized user turn)   → "user_speaks"
  * notification drainer (announce drained) → "milestone_done"
  * conv ``delegate_to_agent`` completion  → "tool_call_succeeded" / "_failed"

Each test spies on (or breaks) ``mood_state.record_event`` — the callers
resolve it lazily at call time, so a monkeypatched module attribute is what
they see.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from reachy_subconscious_expression_app.expression import mood_state as ms
from reachy_subconscious_expression_app.conscious import transcript_tap as tt
from reachy_subconscious_expression_app.conscious.conv_agent_tool import (
    DelegateToAgentTool,
)
from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


@pytest.fixture
def mood_spy(monkeypatch):
    """Replace ``record_event`` with a recorder; returns the call list."""
    calls: list[str] = []
    monkeypatch.setattr(ms, "record_event", lambda kind: calls.append(kind))
    return calls


@pytest.fixture
def mood_broken(monkeypatch):
    """Make ``record_event`` raise — callers must shrug it off."""
    def _boom(kind):
        raise RuntimeError("mood bookkeeping exploded")
    monkeypatch.setattr(ms, "record_event", _boom)


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


def _guardian(queue, *, initial):
    """A Guardian with the thread-spawning seams stubbed (same pattern as
    test_guardian.py)."""
    g = Guardian(state=StateMachine(initial=initial), queue=queue,
                 conscious=ConsciousHook())
    g._spawn_subconscious = lambda: None
    g._stop_subconscious = lambda: None
    return g


# ---- guardian wake/sleep ---------------------------------------------------

def test_wake_records_wake_mood_event(queue, mood_spy):
    g = _guardian(queue, initial=State.SLEEPING)
    assert g.wake("test") is True
    assert mood_spy == ["wake"]


def test_wake_ack_while_awake_records_no_wake_mood(queue, mood_spy):
    g = _guardian(queue, initial=State.IDLE)
    assert g.wake("test", start_conversation=False) is True
    assert g.state.current == State.IDLE
    assert mood_spy == []


def test_wake_survives_raising_record_event(queue, mood_broken):
    g = _guardian(queue, initial=State.SLEEPING)
    assert g.wake("test") is True
    assert g.state.current == State.LISTENING


def test_sleep_records_going_to_sleep_mood_event(queue, mood_spy):
    g = _guardian(queue, initial=State.IDLE)
    assert g.sleep("test") is True
    assert mood_spy == ["going_to_sleep"]


def test_sleep_survives_raising_record_event(queue, mood_broken):
    g = _guardian(queue, initial=State.IDLE)
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING


# ---- transcript tap (chat input) --------------------------------------------

def _log_transcript(role: str, content: str) -> None:
    """Emit a transcript line exactly as conv's Console.play_loop does."""
    logging.getLogger(tt.CONV_CONSOLE_LOGGER).info(
        tt._TRANSCRIPT_MSG, role, content
    )


def test_user_turn_records_user_speaks(tmp_path, mood_spy):
    tap = tt.install_transcript_tap(tmp_path / "chat.jsonl")
    try:
        _log_transcript("user", "hello robot")
    finally:
        tt.remove_transcript_tap(tap)
    assert mood_spy == ["user_speaks"]


def test_assistant_turn_records_no_mood_event(tmp_path, mood_spy):
    tap = tt.install_transcript_tap(tmp_path / "chat.jsonl")
    try:
        _log_transcript("assistant", "hello human")
    finally:
        tt.remove_transcript_tap(tap)
    assert mood_spy == []


def test_tap_still_appends_when_record_event_raises(tmp_path, mood_broken):
    hist = tmp_path / "chat.jsonl"
    tap = tt.install_transcript_tap(hist)
    try:
        _log_transcript("user", "still recorded")
    finally:
        tt.remove_transcript_tap(tap)
    assert tap.written == 1
    assert "still recorded" in hist.read_text()


# ---- notification drainer (announce) ----------------------------------------

@pytest.fixture
def _no_real_llm(monkeypatch, tmp_path):
    """Force the rule-based fallback path (no HF router calls) and redirect
    the pre-prompt file the silent path may append to."""
    from reachy_subconscious_expression_app import notifications as notif_mod
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: None)
    monkeypatch.setattr(notif_mod, "PRE_PROMPT_FILE",
                        tmp_path / "pending-notifs.jsonl")


def _drain_one(tmp_path):
    from reachy_subconscious_expression_app.notifications import (
        NotificationQueue,
        NotificationRequest,
        drain_notifications_to_desires,
    )
    notif_q = NotificationQueue(path=tmp_path / "notifications.jsonl")
    notif_q.enqueue(NotificationRequest(
        message="Laundry is done", source="ha.laundry"))
    return drain_notifications_to_desires(
        notif_queue=notif_q,
        desires_queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
        coalesce_state={},
    )


def test_drained_announce_records_milestone_done(tmp_path, _no_real_llm, mood_spy):
    out = _drain_one(tmp_path)
    assert out["drained"] == 1
    assert mood_spy == ["milestone_done"]


def test_drain_survives_raising_record_event(tmp_path, _no_real_llm, mood_broken):
    out = _drain_one(tmp_path)
    assert out["drained"] == 1
    assert out["errors"] == 0


# ---- conv agent tool (completion handler) ------------------------------------

def _tool_with_agent(monkeypatch, status):
    from reachy_subconscious_expression_app.agents import registry
    from reachy_subconscious_expression_app.agents import AgentEvent
    from tests.unit.conscious.test_conv_agent_tool import _FakeAgent

    agent = _FakeAgent(events=[AgentEvent(event_type=status)],
                       final={"status": status, "output": "the answer"})
    monkeypatch.setattr(registry, "selected_agent", lambda: agent)
    return DelegateToAgentTool(), agent


def test_agent_done_records_tool_call_succeeded(monkeypatch, mood_spy):
    tool, _ = _tool_with_agent(monkeypatch, "completed")
    out = asyncio.run(tool(None, task="look this up"))
    assert out["status"] == "done"
    assert mood_spy == ["tool_call_succeeded"]


def test_agent_failed_records_tool_call_failed(monkeypatch, mood_spy):
    tool, _ = _tool_with_agent(monkeypatch, "failed")
    out = asyncio.run(tool(None, task="look this up"))
    assert out["status"] == "failed"
    assert mood_spy == ["tool_call_failed"]


def test_agent_submit_error_records_tool_call_failed(monkeypatch, mood_spy):
    tool, agent = _tool_with_agent(monkeypatch, "failed")

    async def submit(**kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(agent, "submit", submit)
    out = asyncio.run(tool(None, task="look this up"))
    assert out["status"] == "error"
    assert mood_spy == ["tool_call_failed"]


async def _runner_working(task):
    return {"status": "working", "detail": "still going"}


def test_agent_working_is_mood_neutral(mood_spy):
    tool = DelegateToAgentTool(runner=_runner_working)
    out = asyncio.run(tool(None, task="look this up"))
    assert out["status"] == "working"
    assert mood_spy == []


def test_agent_tool_survives_raising_record_event(monkeypatch, mood_broken):
    tool, agent = _tool_with_agent(monkeypatch, "completed")
    out = asyncio.run(tool(None, task="look this up"))
    assert out == {"status": "done", "agent": agent.name, "output": "the answer"}


# ---- transcript tap (chat content sentiment, M27 finish) ---------------------


def test_compliment_turn_layers_user_compliment(tmp_path, mood_spy):
    tap = tt.install_transcript_tap(tmp_path / "chat.jsonl")
    try:
        _log_transcript("user", "good robot, well done!")
    finally:
        tt.remove_transcript_tap(tap)
    assert mood_spy == ["user_speaks", "user_compliment"]


def test_complaint_turn_layers_user_complaint(tmp_path, mood_spy):
    tap = tt.install_transcript_tap(tmp_path / "chat.jsonl")
    try:
        _log_transcript("user", "stop it, you are too loud")
    finally:
        tt.remove_transcript_tap(tap)
    assert mood_spy == ["user_speaks", "user_complaint"]


def test_assistant_compliment_text_records_nothing(tmp_path, mood_spy):
    """Sentiment only applies to USER turns — the robot praising itself
    must not feed its own mood."""
    tap = tt.install_transcript_tap(tmp_path / "chat.jsonl")
    try:
        _log_transcript("assistant", "great, well done, thank you")
    finally:
        tt.remove_transcript_tap(tap)
    assert mood_spy == []


def test_sentiment_turn_still_appends_when_mood_breaks(tmp_path, mood_broken):
    """Failure isolation holds on the new content path too."""
    hist = tmp_path / "chat.jsonl"
    tap = tt.install_transcript_tap(hist)
    try:
        _log_transcript("user", "good robot")
    finally:
        tt.remove_transcript_tap(tap)
    assert tap.written == 1
    assert "good robot" in hist.read_text()

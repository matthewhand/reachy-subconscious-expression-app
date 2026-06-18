"""Contract tests for M50.3.1 — the two new persistent activation ledgers.

Guardian writes two append-only JSONL ledgers the activations timeline reads:

  * ``guardian-state-history.jsonl`` — one ``{ts, from, to, reason}`` row per
    lifecycle transition (written from the guardian's single ``on_change``
    listener, so EVERY transition lands a row);
  * ``wake-event-history.jsonl``    — one ``{ts, model, score, state}`` row per
    wake-word fire.

These pin the writers in ``live_contracts``:
  * append-on-event (a row lands per call);
  * the guardian StateMachine ``on_change`` path actually drives the state
    writer end-to-end (a real transition logs a row);
  * bounded (whole-file rewrite trims to the cap, oldest dropped);
  * atomic (no stray ``.tmp`` left behind, writer never raises);
  * the readers round-trip + honour ``since_s`` / ``limit`` + degrade on a
    missing/corrupt file.

The paths default to the XDG state dir (next to auto-quiet-history); every
test redirects them to ``tmp_path`` via the env override so nothing touches
the live robot's state.
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    p = tmp_path / "guardian-state-history.jsonl"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_HISTORY_FILE", str(p))
    return p


@pytest.fixture
def wake_file(tmp_path, monkeypatch):
    p = tmp_path / "wake-event-history.jsonl"
    monkeypatch.setenv("REACHY_WAKE_EVENT_HISTORY_FILE", str(p))
    return p


# ---- path resolution -----------------------------------------------------


def test_state_history_path_defaults_to_xdg(monkeypatch, tmp_path):
    """No env override → lands under the XDG state dir (next to auto-quiet)."""
    monkeypatch.delenv("REACHY_GUARDIAN_STATE_HISTORY_FILE", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    p = lc.guardian_state_history_file()
    assert p == tmp_path / "reachy" / "guardian-state-history.jsonl"


def test_wake_history_path_env_override_wins(monkeypatch, tmp_path):
    target = tmp_path / "custom-wake.jsonl"
    monkeypatch.setenv("REACHY_WAKE_EVENT_HISTORY_FILE", str(target))
    assert lc.wake_event_history_file() == target


# ---- guardian state-history writer ---------------------------------------


def test_append_state_event_writes_one_row(state_file):
    assert lc.append_guardian_state_event(
        from_state="IDLE", to_state="LISTENING", reason="wake", ts=100.0)
    lines = state_file.read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row == {"ts": 100.0, "from": "IDLE", "to": "LISTENING", "reason": "wake"}


def test_append_state_event_appends_not_overwrites(state_file):
    lc.append_guardian_state_event(from_state="IDLE", to_state="LISTENING", ts=1.0)
    lc.append_guardian_state_event(from_state="LISTENING", to_state="SPEAKING", ts=2.0)
    rows = [json.loads(x) for x in state_file.read_text().splitlines()]
    assert [r["to"] for r in rows] == ["LISTENING", "SPEAKING"]


def test_state_history_bounded(state_file, monkeypatch):
    """The whole-file rewrite trims to the cap, dropping the oldest rows."""
    monkeypatch.setattr(lc, "MAX_GUARDIAN_STATE_HISTORY_LINES", 5)
    for i in range(12):
        lc.append_guardian_state_event(
            from_state="IDLE", to_state="LISTENING", ts=float(i))
    rows = [json.loads(x) for x in state_file.read_text().splitlines()]
    assert len(rows) == 5
    # oldest dropped → only ts 7..11 survive.
    assert [r["ts"] for r in rows] == [7.0, 8.0, 9.0, 10.0, 11.0]


def test_state_history_atomic_no_tmp_left(state_file):
    lc.append_guardian_state_event(from_state="IDLE", to_state="LISTENING", ts=1.0)
    leftovers = list(state_file.parent.glob(".lc-*"))
    assert leftovers == []


def test_state_writer_never_raises_on_bad_dir(monkeypatch, tmp_path):
    """A path under a file (un-creatable dir) returns False, never raises."""
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    monkeypatch.setenv(
        "REACHY_GUARDIAN_STATE_HISTORY_FILE", str(blocker / "nope.jsonl"))
    assert lc.append_guardian_state_event(
        from_state="IDLE", to_state="LISTENING") is False


def test_read_state_history_roundtrip_and_filters(state_file):
    import time
    now = time.time()
    lc.append_guardian_state_event(from_state="IDLE", to_state="LISTENING", ts=now - 10)
    lc.append_guardian_state_event(from_state="LISTENING", to_state="SPEAKING", ts=now - 5000)
    all_rows = lc.read_guardian_state_history()
    assert len(all_rows) == 2
    recent = lc.read_guardian_state_history(since_s=3600)
    assert len(recent) == 1 and recent[0]["to"] == "LISTENING"
    last1 = lc.read_guardian_state_history(limit=1)
    assert len(last1) == 1 and last1[0]["to"] == "SPEAKING"  # newest kept


def test_read_state_history_missing_file_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "REACHY_GUARDIAN_STATE_HISTORY_FILE", str(tmp_path / "nope.jsonl"))
    assert lc.read_guardian_state_history() == []


# ---- wake-event writer ---------------------------------------------------


def test_append_wake_event_writes_row(wake_file):
    assert lc.append_wake_event(
        model="okay_nabu", score=0.91, state="SLEEPING", ts=42.0)
    row = json.loads(wake_file.read_text().splitlines()[0])
    assert row == {"ts": 42.0, "model": "okay_nabu", "score": 0.91, "state": "SLEEPING"}


def test_wake_history_bounded(wake_file, monkeypatch):
    monkeypatch.setattr(lc, "MAX_WAKE_EVENT_HISTORY_LINES", 3)
    for i in range(8):
        lc.append_wake_event(model="m", score=0.5, ts=float(i))
    rows = [json.loads(x) for x in wake_file.read_text().splitlines()]
    assert [r["ts"] for r in rows] == [5.0, 6.0, 7.0]


def test_read_wake_events_skips_malformed(wake_file):
    wake_file.write_text(
        '{"ts": 1.0, "model": "a", "score": 0.5}\n'
        "garbage line\n"
        '{"ts": 2.0, "model": "b", "score": 0.6}\n')
    rows = lc.read_wake_events()
    assert [r["model"] for r in rows] == ["a", "b"]


# ---- end-to-end: the guardian orchestrator drives both writers ------------


@pytest.fixture
def guardian():
    """A non-running Guardian (no run(), so no threads) — just enough to call
    its _on_state_change / _on_wake_event listeners directly."""
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    return Guardian(wake_model="okay_nabu")


def test_on_state_change_appends_a_transition_row(guardian, state_file):
    """The orchestrator's on_change listener appends one {from,to} row — the
    single, minimal append M50.3.1 adds to the transition path. Wired via
    StateMachine.on_change so EVERY transition lands a row."""
    from reachy_subconscious_expression_app.subconscious.state_machine import State
    guardian._on_state_change(State.IDLE, State.LISTENING)
    guardian._on_state_change(State.LISTENING, State.THINKING)
    rows = [json.loads(x) for x in state_file.read_text().splitlines()]
    assert [(r["from"], r["to"]) for r in rows] == [
        ("IDLE", "LISTENING"), ("LISTENING", "THINKING"),
    ]


def test_state_machine_on_change_is_wired_to_the_writer(guardian, state_file):
    """A real StateMachine transition on the guardian's own state machine
    fires the listener and lands a row — proving the wiring, not just the
    listener body."""
    from reachy_subconscious_expression_app.subconscious.state_machine import State
    # The Guardian registers _on_state_change as an on_change listener in
    # __init__, so a transition on its state machine drives the writer.
    assert guardian.state.transition(State.LISTENING, reason="wake") is True
    rows = [json.loads(x) for x in state_file.read_text().splitlines()]
    assert rows and rows[-1]["from"] == "IDLE" and rows[-1]["to"] == "LISTENING"


def test_on_wake_event_appends_a_wake_row(guardian, wake_file):
    """The orchestrator's wake-detect callback appends one {model,score,state}
    row at the top of _on_wake_event, before any downstream routing."""
    guardian._on_wake_event("okay_nabu", 0.88)
    rows = [json.loads(x) for x in wake_file.read_text().splitlines()]
    assert rows[-1]["model"] == "okay_nabu"
    assert rows[-1]["score"] == 0.88
    assert rows[-1]["state"] == "IDLE"

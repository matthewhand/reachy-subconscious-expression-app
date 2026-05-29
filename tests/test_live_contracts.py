"""Contract tests for live_contracts.py (M59 foundation).

No motors, no network — pure file-contract behavior. Every test redirects
the contract paths into ``tmp_path`` via the documented env vars.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from reachy_subconscious_expression_app import live_contracts as lc


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(tmp_path / "transcript.jsonl"))
    monkeypatch.setenv("REACHY_CONV_BACKEND_FILE", str(tmp_path / "conv.json"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    yield


# --- guardian state -----------------------------------------------------


def test_guardian_state_roundtrip():
    assert lc.read_guardian_state() is None
    assert lc.write_guardian_state("LISTENING", wake_word_armed=True)
    got = lc.read_guardian_state()
    assert got["state"] == "LISTENING"
    assert got["wake_word_armed"] is True
    assert got["since_ts"] <= got["updated_at"]


def test_guardian_state_explicit_since_ts():
    lc.write_guardian_state("SLEEPING", wake_word_armed=False, since_ts=1000.0)
    got = lc.read_guardian_state()
    assert got["since_ts"] == 1000.0
    assert got["wake_word_armed"] is False


def test_guardian_state_corrupt_returns_none():
    lc.guardian_state_file().write_text("{not json")
    assert lc.read_guardian_state() is None


# --- transcript feed ----------------------------------------------------


def test_transcript_append_and_read():
    assert lc.read_transcript_events() == []
    lc.append_transcript_event(
        text="turn on the lights",
        intent="clarify",
        primitives=["head_tilt_roll"],
        intensity=0.5,
        model="google/gemma-4-26B-A4B-it",
        latency_s=2.1,
    )
    events = lc.read_transcript_events()
    assert len(events) == 1
    e = events[0]
    assert e["text"] == "turn on the lights"
    assert e["intent"] == "clarify"
    assert e["primitives"] == ["head_tilt_roll"]
    assert e["model"] == "google/gemma-4-26B-A4B-it"
    assert e["role"] == "user"


def test_transcript_defaults_for_uncategorised():
    lc.append_transcript_event(text="hello")
    e = lc.read_transcript_events()[0]
    assert e["primitives"] == []
    assert e["intent"] is None
    assert e["intensity"] is None


def test_transcript_is_bounded(monkeypatch):
    monkeypatch.setattr(lc, "MAX_TRANSCRIPT_LINES", 5)
    for i in range(12):
        lc.append_transcript_event(text=f"msg {i}")
    events = lc.read_transcript_events()
    assert len(events) == 5
    assert events[0]["text"] == "msg 7"
    assert events[-1]["text"] == "msg 11"


def test_transcript_limit_and_since():
    base = time.time()
    for i in range(5):
        lc.append_transcript_event(text=f"m{i}", ts=base - (10 - i))
    assert len(lc.read_transcript_events(limit=2)) == 2
    # since_s window: only the last couple fall inside a 7s window
    recent = lc.read_transcript_events(since_s=7.0)
    assert all(r["text"] in {"m3", "m4"} for r in recent)


def test_transcript_skips_malformed_lines():
    p = lc.transcript_file()
    p.write_text('{"ts": 1, "text": "ok"}\nNOT JSON\n{"ts": 2, "text": "ok2"}\n')
    events = lc.read_transcript_events()
    assert [e["text"] for e in events] == ["ok", "ok2"]


def test_transcript_missing_file_is_empty():
    assert lc.read_transcript_events(since_s=10, limit=5) == []


# --- conv backend -------------------------------------------------------


def test_conv_backend_roundtrip():
    assert lc.read_conv_backend() is None
    lc.write_conv_backend(
        backend="huggingface",
        display="Hugging Face",
        model="some-model",
        connection_mode="deployed",
    )
    got = lc.read_conv_backend()
    assert got["backend"] == "huggingface"
    assert got["display"] == "Hugging Face"
    assert got["connection_mode"] == "deployed"


# --- conv pidfile -------------------------------------------------------


def test_conv_pid_roundtrip_and_clear():
    assert lc.read_conv_pid() is None
    lc.write_conv_pid(4242)
    assert lc.read_conv_pid() == 4242
    lc.clear_conv_pid()
    assert lc.read_conv_pid() is None


def test_conv_pid_defaults_to_getpid():
    lc.write_conv_pid()
    assert lc.read_conv_pid() == os.getpid()


def test_conv_pid_garbage_returns_none():
    lc.conv_pidfile().write_text("not-a-pid")
    assert lc.read_conv_pid() is None


# --- control channel ----------------------------------------------------


def test_guardian_request_write_consume():
    assert lc.consume_guardian_request() is None
    assert lc.write_guardian_request(lc.VERB_KILL_MOTORS)
    assert lc.consume_guardian_request() == "kill_motors"
    # consumed → gone
    assert lc.consume_guardian_request() is None


def test_known_verbs_present():
    assert lc.VERB_KILL_MOTORS in lc.KNOWN_VERBS
    assert lc.VERB_TERMINATE_CONV in lc.KNOWN_VERBS
    assert lc.VERB_SLEEP in lc.KNOWN_VERBS
    assert lc.VERB_WAKE in lc.KNOWN_VERBS


# --- atomicity / no tmp leak --------------------------------------------


def test_no_tmp_leak_on_success(tmp_path):
    lc.write_guardian_state("IDLE")
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".lc-")]
    assert leftovers == []

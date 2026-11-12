"""Issue #205: in-memory Health counters + owner-only snapshot socket."""
from __future__ import annotations

import json
import os
import stat
import threading

import pytest

from reachy_subconscious_expression_app.core import obs_status as obs
from reachy_subconscious_expression_app.conversation import pipecat_client as pc


@pytest.fixture(autouse=True)
def _clean():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def test_turn_ring_keeps_last_five_newest_first():
    for i in range(7):
        obs.record_turn(heard=f"q{i}", reply=f"a{i}", total_s=1.0)
    turns = obs.snapshot()["turns"]
    assert [t["heard"] for t in turns] == ["q6", "q5", "q4", "q3", "q2"]


def test_turn_text_is_clipped_and_error_marks_not_ok():
    obs.record_turn(heard="x" * 500, error="chat model unavailable")
    t = obs.snapshot()["turns"][0]
    assert len(t["heard"]) == obs.TEXT_MAX and not t["ok"]
    assert t["error"] == "chat model unavailable"


def test_hooks_never_write_to_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    written = []
    real_open = open

    def spy(file, mode="r", *a, **k):
        if any(c in mode for c in "wax+"):
            written.append(file)
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", spy)
    obs.note_heard_text("secret words")
    obs.note_reply_text("reply words", "bot-llm-text")
    obs.record_turn(stt_s=0.2)
    obs.bump("drops")
    obs.snapshot()
    assert written == [] and list(tmp_path.iterdir()) == []


def test_reply_text_uses_one_source_per_turn():
    obs.note_reply_text("Hello ", "bot-tts-text")
    obs.note_reply_text("Hello there", "bot-llm-text")
    obs.note_reply_text("Hello", "bot-transcription")
    obs.record_turn()
    assert obs.snapshot()["turns"][0]["reply"] == "Hello there"
    obs.record_turn()
    assert obs.snapshot()["turns"][0]["reply"] == ""


def test_chat_start_resets_per_chat_counters_only():
    obs.bump("drops")
    obs.bump("chat_drops", 2)
    obs.bump("chat_reconnects")
    obs.note_reply_done(1.0, 2.0, 1.5, 0.5)
    obs.note_chat_start(now=100.0)
    p = obs.snapshot(now=130.0)["pipecat"]
    assert (p["drops"], p["reconnects"], p["drops_total"]) == (0, 0, 1)
    assert p["session_age_s"] == 30.0
    assert obs.snapshot()["audio"]["reply_rx_s"] == 0.0


def test_session_connected_time():
    obs.note_session_state("connected", now=50.0)
    p = obs.snapshot(now=60.0)["pipecat"]
    assert p["connected"] and p["connected_for_s"] == 10.0
    obs.note_session_state("failed")
    assert obs.snapshot()["pipecat"]["connected_at"] is None


def test_label_comes_from_env_and_is_short(monkeypatch):
    monkeypatch.delenv(obs.LABEL_ENV, raising=False)
    assert obs.pipecat_label() == "default"
    monkeypatch.setenv(obs.LABEL_ENV, "staging")
    assert obs.snapshot()["pipecat"]["label"] == "staging"
    monkeypatch.setenv(obs.LABEL_ENV, "x" * 80)
    assert len(obs.pipecat_label()) == 24


def test_speaker_underruns_are_none_until_counted():
    assert obs.snapshot()["audio"]["speaker_underruns"] is None


def test_socket_round_trip_is_owner_only(tmp_path, monkeypatch):
    monkeypatch.setattr(obs, "_server_started", False)
    path = tmp_path / "obs.sock"
    assert obs.read_snapshot(path) is None
    assert obs.start_server(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    obs.record_turn(heard="hi", reply="hello")
    snap = obs.read_snapshot(path)
    assert snap["turns"][0]["reply"] == "hello"
    assert any(t.name == "obs-status" for t in threading.enumerate())


def test_rtvi_parsing_routes_heard_and_reply():
    pc.note_rtvi_text(json.dumps({"type": "user-transcription",
                                  "data": {"text": "what time is it", "final": False}}))
    pc.note_rtvi_text(json.dumps({"type": "user-transcription",
                                  "data": {"text": "what time is it?", "final": True}}))
    pc.note_rtvi_text(json.dumps({"type": "bot-llm-text", "data": {"text": "It is "}}))
    pc.note_rtvi_text(json.dumps({"type": "bot-llm-text", "data": {"text": "noon."}}).encode())
    pc.note_rtvi_text('{"type": "bot-llm-text", "data": ')  # broken JSON ignored
    pc.note_rtvi_text(json.dumps({"type": "metrics", "data": {"text": "nope"}}))
    pc.note_rtvi_text(None)
    obs.record_turn()
    t = obs.snapshot()["turns"][0]
    assert t["heard"] == "what time is it?" and t["reply"] == "It is noon."

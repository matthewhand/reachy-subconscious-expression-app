"""M59 — WebUI surfacing + controls + Signals-tab UI for the live
conversation→expression pipeline.

Covers:
  * M59.1 — /state.guardian reads live_contracts.read_guardian_state()
  * M59.2 — GET /transcript + the compact /state.transcript slice
  * M59.3 — /state.conv_backend reads live_contracts.read_conv_backend()
  * M59.4/.5 — POST /control/terminate_motors + /control/terminate_conversation
               write the right guardian verb
  * Signals-tab render — the new badges + buttons appear in the HTML
  * Failure isolation — /state still 200 when every M59 file is missing.

All tests redirect live_contracts' file paths into tmp_path via the
documented env vars; no hardware, no real guardian.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate_live_files(tmp_path, monkeypatch):
    """Point every live_contracts file at tmp_path so tests never touch
    /tmp state and never collide with a running robot."""
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(tmp_path / "transcript.jsonl"))
    monkeypatch.setenv("REACHY_CONV_BACKEND_FILE", str(tmp_path / "conv.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "request.txt"))
    return tmp_path


# ---- M59.1 guardian state ----------------------------------------------

def test_state_guardian_reads_live_contract(client):
    live_contracts.write_guardian_state("LISTENING", wake_word_armed=True)
    g = client.get("/state").json()["guardian"]
    assert g["state"] == "LISTENING"
    assert g["wake_word_armed"] is True


def test_state_guardian_disarmed(client):
    live_contracts.write_guardian_state("SLEEPING", wake_word_armed=False)
    g = client.get("/state").json()["guardian"]
    assert g["state"] == "SLEEPING"
    assert g["wake_word_armed"] is False


def test_state_guardian_missing_file_is_unknown(client):
    g = client.get("/state").json()["guardian"]
    assert g["state"] == "unknown"
    assert g["wake_word_armed"] is None


def test_state_guardian_includes_guard_mode_engaged(client):
    """GET /state must not Pydantic-strip guard_mode_engaged (overview poll)."""
    live_contracts.write_guardian_state(
        "IDLE", wake_word_armed=True, guard_mode_engaged=True)
    g = client.get("/state").json()["guardian"]
    assert g["state"] == "IDLE"
    assert g["guard_mode_engaged"] is True
    live_contracts.write_guardian_state("IDLE", wake_word_armed=True)
    g2 = client.get("/state").json()["guardian"]
    assert g2["guard_mode_engaged"] is False


# ---- M59.2 transcript feed ---------------------------------------------

def test_transcript_endpoint_returns_events_and_model(client, monkeypatch):
    monkeypatch.setattr(server, "_state_model_id", lambda: "test/model-x")
    live_contracts.append_transcript_event(
        text="hello reachy", intent="greet",
        primitives=["welcoming1"], intensity=0.6, model="llm-x",
    )
    body = client.get("/transcript").json()
    assert body["count"] == 1
    assert body["model_id"] == "test/model-x"
    ev = body["events"][0]
    assert ev["text"] == "hello reachy"
    assert ev["intent"] == "greet"
    assert ev["primitives"] == ["welcoming1"]
    assert ev["intensity"] == pytest.approx(0.6)


def test_transcript_limit_query(client):
    for i in range(5):
        live_contracts.append_transcript_event(text=f"u{i}")
    body = client.get("/transcript?limit=2").json()
    assert body["count"] == 2
    assert [e["text"] for e in body["events"]] == ["u3", "u4"]


def test_transcript_missing_file_is_empty(client):
    body = client.get("/transcript").json()
    assert body["count"] == 0
    assert body["events"] == []


def test_state_inlines_transcript_tail(client):
    for i in range(12):
        live_contracts.append_transcript_event(text=f"m{i}")
    transcript = client.get("/state").json()["transcript"]
    # _STATE_TRANSCRIPT_TAIL == 10
    assert len(transcript) == 10
    assert transcript[-1]["text"] == "m11"


# ---- M59.3 conv backend -------------------------------------------------

def test_state_conv_backend_reads_live_contract(client):
    live_contracts.write_conv_backend(
        backend="openai_realtime", display="OpenAI Realtime",
        model="gpt-realtime", connection_mode="websocket",
    )
    cb = client.get("/state").json()["conv_backend"]
    assert cb["backend"] == "openai_realtime"
    assert cb["display"] == "OpenAI Realtime"
    assert cb["model"] == "gpt-realtime"
    assert cb["connection_mode"] == "websocket"


def test_state_conv_backend_missing_is_null(client):
    assert client.get("/state").json()["conv_backend"] is None


# ---- M59.4 / M59.5 control verbs ---------------------------------------

def test_terminate_motors_writes_kill_verb(client):
    r = client.post("/control/terminate_motors")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "verb": live_contracts.VERB_KILL_MOTORS}
    assert live_contracts.consume_guardian_request() == live_contracts.VERB_KILL_MOTORS


def test_terminate_conversation_writes_terminate_verb(client):
    r = client.post("/control/terminate_conversation")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "verb": live_contracts.VERB_TERMINATE_CONV}
    assert live_contracts.consume_guardian_request() == live_contracts.VERB_TERMINATE_CONV


# ---- failure isolation --------------------------------------------------

def test_state_200_with_all_m59_files_missing(client):
    """Every M59 producer file is absent (env points at tmp_path with no
    files written) — /state must still 200 with the keys present."""
    body = client.get("/state").json()
    assert client.get("/state").status_code == 200
    assert body["guardian"]["state"] == "unknown"
    assert body["conv_backend"] is None
    assert body["transcript"] == []


def test_state_isolated_when_guardian_helper_raises(client, monkeypatch):
    def _boom():
        raise RuntimeError("guardian read blew up")
    monkeypatch.setattr(server, "_state_guardian", _boom)
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["guardian"] is None


# ---- Signals-tab render -------------------------------------------------

def test_signals_tab_renders_m59_panels(client):
    html = client.get("/signals").text
    # badges moved/hidden in slim live; core lightweight markers remain (ambient, motor)
    assert "ambient-chart" in html
    assert "motor_controller" in html
    # Live 3D moved to Operating Mode → Puppet
    assert "reachy-3d" not in html


def test_puppet_panel_hosts_3d_canvas(client):
    html = client.get("/glance?mode=puppet").text
    assert 'data-testid="panel-puppet"' in html
    assert "reachy-3d" in html
    assert "robot_3d.js" in html


def test_motors_tab_renders_m59_estops(client):
    """E-stops stay global in base; motor sim lives under Puppet."""
    html = client.get("/glance?mode=puppet").text
    assert 'terminate_motors' in html
    assert '/control/terminate' in html
    assert 'e-stop' in html.lower()
    assert 'data-testid="simulate-wake-btn"' in html
    assert 'settings' in html.lower()

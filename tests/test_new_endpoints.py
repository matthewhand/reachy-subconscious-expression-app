"""Contract tests for the new client-facing endpoints added alongside
the OpenAPI critic fan-out:

  - GET/POST/DELETE /personas/current + /personas/select  (closes M26 gap)
  - GET /notify/queue_backend                              (M20.5 introspection)
  - POST /pre_prompts/consume                              (closes M21.5 gap)
  - GET /notify/vocabulary                                 (already shipped, smoke-tested)
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_CURRENT_PERSONA_FILE", str(tmp_path / "current.txt"))
    monkeypatch.setenv("REACHY_NOTIFICATIONS_PATH", str(tmp_path / "notify.jsonl"))
    monkeypatch.delenv("MQTT_HOST", raising=False)
    # PRE_PROMPT_FILE is a module-level constant (no env override yet); patch it
    # so tests don't read or trample the live /tmp/reachy-pending-notifications.jsonl.
    from reachy_subconscious_expression_app import notifications as _n
    monkeypatch.setattr(_n, "PRE_PROMPT_FILE", tmp_path / "pre.jsonl")
    _n._reset_default_queue_for_testing()
    from reachy_subconscious_expression_app.webui import server
    return TestClient(server.app)


# ---------- /personas/* ---------------------------------------------------

def test_personas_current_returns_default_when_no_pick(client):
    r = client.get("/personas/current")
    assert r.status_code == 200
    body = r.json()
    assert body["is_default"] is True
    assert body["name"] == "Nabu"  # default per M26


def test_personas_select_persists_pick(client):
    r = client.post("/personas/select", data={"name": "Luna"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "id": "hey_luna", "name": "Luna"}

    r2 = client.get("/personas/current")
    assert r2.json()["name"] == "Luna"
    assert r2.json()["is_default"] is False


def test_personas_select_rejects_unknown(client):
    r = client.post("/personas/select", data={"name": "Frodo"})
    assert r.status_code == 400
    assert "Frodo" in r.json()["error"]
    assert "valid names" in r.json()["error"].lower()


def test_personas_select_accepts_wake_id(client):
    """`hey_monster` is a valid wake-id (the agent rename surfaced this)
    even though the display name is 'Boris'."""
    r = client.post("/personas/select", data={"name": "hey_monster"})
    assert r.status_code == 200
    assert r.json()["name"] == "Boris"


def test_personas_delete_clears_pick(client):
    client.post("/personas/select", data={"name": "Lex"})
    r = client.delete("/personas/current")
    assert r.status_code == 200 and r.json()["cleared"] is True
    assert client.get("/personas/current").json()["name"] == "Nabu"


# ---------- /notify/queue_backend -----------------------------------------

def test_queue_backend_reports_jsonl_when_mqtt_unset(client):
    r = client.get("/notify/queue_backend")
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "jsonl"
    assert body["backend"] == "NotificationQueue"
    assert body["mqtt_host_env_set"] is False
    assert body["jsonl_path"]  # non-empty


# ---------- /pre_prompts/consume ------------------------------------------

def test_pre_prompts_consume_empty_returns_zero(client):
    r = client.post("/pre_prompts/consume")
    assert r.status_code == 200
    assert r.json() == {"count": 0, "entries": [], "prompt_block": ""}


def test_pre_prompts_consume_is_destructive(client):
    """First call drains the file; second call sees nothing."""
    from reachy_subconscious_expression_app.notifications import (
        NotificationRequest, NotificationClassification, append_pre_prompt_entry,
    )
    req = NotificationRequest(
        message="door opened", urgency="low", source="ha:front_door",
    )
    cls = NotificationClassification(
        urgency="low", intent="status", prosody="calm",
        spoken_announcement="front door opened",
    )
    append_pre_prompt_entry(req, cls)

    r1 = client.post("/pre_prompts/consume")
    assert r1.json()["count"] == 1
    assert "door opened" in r1.json()["prompt_block"]

    r2 = client.post("/pre_prompts/consume")
    assert r2.json()["count"] == 0


# ---------- /notify/vocabulary --------------------------------------------

def test_notify_vocabulary_lists_all_enums(client):
    r = client.get("/notify/vocabulary")
    assert r.status_code == 200
    body = r.json()
    assert set(body["urgency"]) == {"low", "medium", "high", "critical"}
    assert "alert" in body["intent"]
    assert "calm" in body["prosody"]

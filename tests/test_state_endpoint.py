"""Contract tests for M49.4 — `GET /state` aggregator.

The aggregator collapses 5+ separate GETs (plus /tmp scrapes) into one
HTTP call that returns a stable, documented shape. These tests pin down
the three contracts the rest of the system relies on:

* All top-level keys are always present (clients can rely on the shape).
* Sub-block isolation: a failing helper returns `null` for that block,
  never 500 for the whole call.
* `subconscious.alive` tracks the motor-state file mtime — that's the
  liveness story.

Companion file to `test_landing_endpoint.py` (M49.3 `/api`); the two
endpoints share the spirit but not implementation.
"""

from __future__ import annotations

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


# ---- shape -------------------------------------------------------------

EXPECTED_TOP_LEVEL_KEYS = {
    "ts",
    "subconscious",
    "conscious",
    "guardian",
    "mood",
    "queue",
    "quiet_mode",
    "intro_pool_mode",
    "current_persona",
    "current_voice_engine",
    "current_model_id",
}


def test_state_returns_200_with_all_top_level_keys(client):
    """The contract: every top-level key is always present, even when its
    sub-block is broken. Clients can rely on the shape."""
    r = client.get("/state")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == EXPECTED_TOP_LEVEL_KEYS, (
        f"missing/extra keys: got {sorted(body.keys())}"
    )
    # ts must be a parseable ISO string
    assert isinstance(body["ts"], str) and "T" in body["ts"]


def test_state_response_model_is_nested_pydantic():
    """OpenAPI must surface the full nested shape, not a single opaque dict —
    this is why we use Pydantic sub-models. If someone replaces them with
    `dict | None`, /docs stops being useful."""
    schema = server.StateResponse.model_json_schema()
    assert set(schema["properties"].keys()) == EXPECTED_TOP_LEVEL_KEYS
    # The aggregator pulls nested $refs (or anyOf with $ref), not bare dicts.
    sub = schema["properties"]["subconscious"]
    # Pydantic v2: nullable sub-models render as `anyOf: [{$ref}, {type: null}]`.
    assert "anyOf" in sub or "$ref" in sub


# ---- sub-block failure isolation ---------------------------------------

def test_state_subblock_failure_isolation(client, monkeypatch):
    """If one sub-helper raises, that block becomes null — the rest of the
    response still returns 200. This is the single most important property
    of the aggregator: it never goes silent because one optional file is
    missing or one module import is broken."""
    def _boom():
        raise RuntimeError("simulated failure")
    monkeypatch.setattr(server, "_state_mood", _boom)

    r = client.get("/state")
    assert r.status_code == 200
    body = r.json()
    # The targeted sub-block is null...
    assert body["mood"] is None
    # ...and everything else still rendered.
    assert body["ts"] is not None
    # Other top-level keys are still present (may be null if other helpers
    # also fail on this host, but the KEY must be there).
    for k in EXPECTED_TOP_LEVEL_KEYS:
        assert k in body, f"missing key {k} after isolated failure"


# ---- subconscious liveness ---------------------------------------------

def test_state_subconscious_alive_flag_tracks_motor_state_freshness(
    client, monkeypatch, tmp_path,
):
    """`subconscious.alive` is derived from the motor_state file mtime —
    fresh file = alive=true, stale file = alive=false. This is the contract
    a UI relies on to render the "is the robot's body running?" indicator."""
    # Point motor_state at a tmp file so we can age it without touching the
    # real one.
    fake = tmp_path / "motor-state.json"
    fake.write_text(json.dumps({
        "ts": time.time(),
        "current_primitive": "thoughtful1",
        "kind": "emotion",
        "started_at": time.time(),
        "duration_s": 1.5,
        "motors_at_rest": False,
        "queue_depth": 2,
        "completed_count": 7,
        "last_completed_at": None,
    }))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(fake))

    # --- fresh mtime: alive=true ---
    os.utime(fake, (time.time(), time.time()))
    r = client.get("/state")
    assert r.status_code == 200
    sub = r.json()["subconscious"]
    assert sub is not None
    assert sub["alive"] is True
    # Pass-through fields from the file:
    assert sub["current_primitive"] == "thoughtful1"
    assert sub["queue_depth"] == 2
    assert sub["completed_count"] == 7
    assert sub["motors_at_rest"] is False

    # --- old mtime (well past _MOTOR_STATE_FRESH_S): alive=false ---
    old = time.time() - (server._MOTOR_STATE_FRESH_S + 60)
    os.utime(fake, (old, old))
    r2 = client.get("/state")
    sub2 = r2.json()["subconscious"]
    assert sub2 is not None
    assert sub2["alive"] is False

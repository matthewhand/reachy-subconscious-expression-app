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
    # M50.3 — ambient-noise + auto-quiet history sub-blocks. Both always
    # present (even when their producer file is missing) so the UI can
    # rely on the keys.
    "ambient_noise",
    "auto_quiet_history",
    # M59 — conversation-pipeline sub-blocks.
    "conv_backend",
    "transcript",
    "audio",
    "processing_scope",
    "processing_plan",
    "think_cue",
    "voice_path",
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


# ---- M50.3 ambient noise + auto-quiet history -------------------------

def _seed_ambient_file(tmp_path, monkeypatch, **overrides):
    """Helper: write a representative ambient-noise file matching the
    real M50.1 publisher contract (see wakewords/ambient_noise.py) into
    tmp_path and point the reader at it. Returns the payload that was
    written so the test can compare round-trip."""
    payload = {
        "ts": time.time(),
        "rms_now": 0.42,
        "rms_5min_avg": 0.18,
        "rms_30min_avg": 0.12,
        "classification": "normal",
        "samples_n": 1200,
        "suppressed": False,
        "thresholds": {
            "silent": 0.01, "quiet": 0.05, "normal": 0.15, "loud": 0.30,
        },
    }
    payload.update(overrides)
    p = tmp_path / "ambient.json"
    p.write_text(json.dumps(payload))
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_FILE", str(p))
    return payload


def _seed_history_file(tmp_path, monkeypatch, entries):
    """Helper: write a JSONL auto-quiet history at tmp_path and point the
    reader at it. Each entry should match the M50.2 row contract."""
    p = tmp_path / "history.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    monkeypatch.setenv("REACHY_AUTO_QUIET_HISTORY_FILE", str(p))
    return p


def test_state_ambient_noise_sub_block_matches_m50_1_shape(
    client, monkeypatch, tmp_path,
):
    """When the M50.1 file is present, /state surfaces every field the
    Signals tab needs to draw the live meter — rms_now, the rolling
    5/30-min averages, current classification, suppressed flag,
    thresholds — without an extra fetch."""
    written = _seed_ambient_file(tmp_path, monkeypatch)

    r = client.get("/state")
    assert r.status_code == 200
    block = r.json()["ambient_noise"]
    assert block is not None
    assert block["rms_now"] == pytest.approx(written["rms_now"])
    assert block["rms_5min_avg"] == pytest.approx(written["rms_5min_avg"])
    assert block["rms_30min_avg"] == pytest.approx(written["rms_30min_avg"])
    assert block["classification"] == "normal"
    assert block["suppressed"] is False
    assert block["samples_n"] == written["samples_n"]
    assert block["thresholds"] == written["thresholds"]


def test_state_ambient_noise_missing_file_is_null_not_500(
    client, monkeypatch, tmp_path,
):
    """No M50.1 file yet (sensor hasn't booted) → block is null, response
    is still 200. Failure isolation is the whole point of the aggregator."""
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_FILE", str(tmp_path / "does-not-exist.json"),
    )
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["ambient_noise"] is None
    # Other keys still present.
    assert "auto_quiet_history" in r.json()


def test_state_ambient_noise_suppressed_surfaces_correctly(
    client, monkeypatch, tmp_path,
):
    """When the conv-app owns the mic, M50.1 sets `suppressed=true` and
    the Signals tab renders "muted: conv active". /state must propagate
    the flag without mutation."""
    _seed_ambient_file(tmp_path, monkeypatch, suppressed=True)
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["ambient_noise"]["suppressed"] is True


def test_state_auto_quiet_history_returns_last_10(
    client, monkeypatch, tmp_path,
):
    """The history file is append-only; /state must return only the most
    recent _AUTO_QUIET_HISTORY_TAIL entries so a long-running session
    doesn't bloat the response."""
    entries = [
        {"ts": 1000.0 + i, "rms_avg_at_trigger": 0.7,
         "duration_s": 60.0, "classification": "loud"}
        for i in range(25)
    ]
    _seed_history_file(tmp_path, monkeypatch, entries)
    r = client.get("/state")
    assert r.status_code == 200
    hist = r.json()["auto_quiet_history"]
    assert len(hist) == server._AUTO_QUIET_HISTORY_TAIL
    # The slice is the *tail* — last entry's ts wins.
    assert hist[-1]["ts"] == pytest.approx(1000.0 + 24)


def test_state_auto_quiet_history_missing_file_is_empty_list(
    client, monkeypatch, tmp_path,
):
    """No history file (no auto-quiet has ever fired) → empty list, not
    null and not 500. Lets the Signals tab safely iterate without a
    None-check."""
    monkeypatch.setenv(
        "REACHY_AUTO_QUIET_HISTORY_FILE", str(tmp_path / "no-history.jsonl"),
    )
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["auto_quiet_history"] == []


def test_state_auto_quiet_history_malformed_lines_are_skipped(
    client, monkeypatch, tmp_path,
):
    """If a writer crashes mid-line we get half-written JSON. Skip the
    bad line, keep the good ones — the aggregator must never go silent
    over a partial flush."""
    p = tmp_path / "history.jsonl"
    p.write_text(
        json.dumps({"ts": 1.0, "rms_avg_at_trigger": 0.7,
                    "duration_s": 30.0, "classification": "loud"}) + "\n"
        + "{not-json\n"
        + json.dumps({"ts": 2.0, "rms_avg_at_trigger": 0.8,
                      "duration_s": 45.0, "classification": "very_loud"}) + "\n"
    )
    monkeypatch.setenv("REACHY_AUTO_QUIET_HISTORY_FILE", str(p))
    r = client.get("/state")
    assert r.status_code == 200
    hist = r.json()["auto_quiet_history"]
    assert len(hist) == 2
    assert {h["ts"] for h in hist} == {1.0, 2.0}


def test_state_voice_path_is_local_by_default(client):
    from reachy_subconscious_expression_app.conversation import voice_mode as vm
    from reachy_subconscious_expression_app.core import user_settings as us

    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["voice_path"] == "local"


def test_state_voice_path_surfaces_pipecat_unavailable(client, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.conversation import voice_mode as vm
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us-state.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    vm.set_mode(vm.MODE_PIPECAT)
    r = client.get("/state")
    assert r.status_code == 200
    assert r.json()["voice_path"] == "pipecat_unavailable"
    vm.clear_session_override()
    vm.clear_voice_path()
    us._cache["key"] = None
    us._cache["data"] = {}

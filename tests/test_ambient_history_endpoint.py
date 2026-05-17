"""Contract tests for M50.5 — `GET /ambient_noise/history`.

The endpoint serves the tail of the rolling JSONL the M50.1+M50.5
publisher appends to on every ~5 s tick, so the Signals tab can render
a real time-series chart of room loudness over 1h–5h windows.

Pinned contracts:

* Top-level shape: ``{ts_now, since_s, count, thresholds, samples[]}``.
* Each sample: ``{ts, rms, classification, suppressed}`` — ``rms`` is
  nullable (publisher writes ``null`` when the conv app owns the mic).
* ``since_s`` filters out older rows.
* Missing file → ``{count: 0, samples: []}`` (no 500 — failure-isolated
  like the M49.4 /state pattern).
* Validation: ``since_s`` must be in ``[1, 18000]`` (5 h cap matches the
  publisher's on-disk cap).
* OpenAPI tag is ``state`` per the M49.2 scheme.

Companion to `tests/test_state_endpoint.py` (M49.4 /state aggregator).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


def _seed_history(path: Path, samples: list[dict]) -> None:
    """Write the given sample dicts to ``path`` as JSONL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")


# ---- shape -------------------------------------------------------------

def test_history_endpoint_returns_200_with_expected_top_level_keys(
        client, tmp_path, monkeypatch):
    """Even on an empty / missing file the shape is stable."""
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_HISTORY_FILE",
        str(tmp_path / "missing.jsonl"),
    )
    r = client.get("/ambient_noise/history")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {
        "ts_now", "since_s", "count", "thresholds", "samples",
    }
    assert body["count"] == 0
    assert body["samples"] == []
    assert body["since_s"] == 3600   # default 1 h
    # thresholds always present so the chart can draw bands even when
    # the snapshot file is also missing.
    assert isinstance(body["thresholds"], dict)
    for k in ("silent", "quiet", "normal", "loud"):
        assert k in body["thresholds"]


def test_history_endpoint_default_since_s_is_one_hour(client, tmp_path, monkeypatch):
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_HISTORY_FILE",
        str(tmp_path / "missing.jsonl"),
    )
    r = client.get("/ambient_noise/history")
    assert r.json()["since_s"] == 3600


def test_history_endpoint_returns_recent_samples(
        client, tmp_path, monkeypatch):
    """Sample within the window is returned with the per-line schema."""
    hist = tmp_path / "history.jsonl"
    now = time.time()
    _seed_history(hist, [
        {"ts": now - 200, "rms": 0.05,
         "classification": "quiet", "suppressed": False},
        {"ts": now - 100, "rms": 0.18,
         "classification": "loud", "suppressed": False},
    ])
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", str(hist))

    r = client.get("/ambient_noise/history?since_s=300")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert len(body["samples"]) == 2
    sample_keys = set(body["samples"][0].keys())
    assert sample_keys == {"ts", "rms", "classification", "suppressed"}
    assert body["samples"][1]["classification"] == "loud"


def test_history_endpoint_since_s_filters_older_rows(
        client, tmp_path, monkeypatch):
    """Rows with ts older than now - since_s must be dropped."""
    hist = tmp_path / "history.jsonl"
    now = time.time()
    _seed_history(hist, [
        # Stale (2h old) — should be dropped on since_s=600
        {"ts": now - 7200, "rms": 0.10,
         "classification": "normal", "suppressed": False},
        # Recent — kept
        {"ts": now - 100, "rms": 0.05,
         "classification": "quiet", "suppressed": False},
    ])
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", str(hist))

    r = client.get("/ambient_noise/history?since_s=600")
    body = r.json()
    assert body["count"] == 1
    assert body["samples"][0]["rms"] == pytest.approx(0.05)


def test_history_endpoint_preserves_suppressed_null_rms(
        client, tmp_path, monkeypatch):
    """The publisher writes rms=null when suppressed. The endpoint
    surfaces those rows verbatim so the UI can render gaps."""
    hist = tmp_path / "history.jsonl"
    now = time.time()
    _seed_history(hist, [
        {"ts": now - 50, "rms": None,
         "classification": "silent", "suppressed": True},
    ])
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", str(hist))

    r = client.get("/ambient_noise/history?since_s=300")
    body = r.json()
    assert body["count"] == 1
    assert body["samples"][0]["rms"] is None
    assert body["samples"][0]["suppressed"] is True


def test_history_endpoint_missing_file_returns_empty(
        client, tmp_path, monkeypatch):
    """Failure-isolated: missing file → 200 + empty samples, never 500."""
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_HISTORY_FILE",
        str(tmp_path / "does-not-exist.jsonl"),
    )
    r = client.get("/ambient_noise/history?since_s=300")
    assert r.status_code == 200
    assert r.json()["count"] == 0
    assert r.json()["samples"] == []


def test_history_endpoint_skips_malformed_lines(
        client, tmp_path, monkeypatch):
    """A half-written line at the tail (publisher crash) must not 500
    the whole tail — drop just the bad line."""
    hist = tmp_path / "history.jsonl"
    now = time.time()
    hist.write_text(
        json.dumps({"ts": now - 10, "rms": 0.07,
                    "classification": "normal", "suppressed": False}) + "\n"
        + "{not valid json\n"
        + json.dumps({"ts": now - 5, "rms": 0.18,
                      "classification": "loud", "suppressed": False}) + "\n"
    )
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", str(hist))
    r = client.get("/ambient_noise/history?since_s=60")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2     # bad line skipped, good ones kept


def test_history_endpoint_caps_since_s_at_five_hours(client):
    """since_s > 18000 (5 h) is rejected — matches the publisher's cap."""
    r = client.get("/ambient_noise/history?since_s=100000")
    assert r.status_code == 422   # FastAPI's default validation envelope


def test_history_endpoint_rejects_zero_since_s(client):
    """since_s must be >= 1."""
    r = client.get("/ambient_noise/history?since_s=0")
    assert r.status_code == 422


def test_history_endpoint_is_tagged_state_in_openapi(client):
    """M49.2 tag scheme: this endpoint groups under `state` next to /state."""
    r = client.get("/openapi.json")
    assert r.status_code == 200
    spec = r.json()
    op = spec["paths"]["/ambient_noise/history"]["get"]
    assert "state" in op["tags"]


def test_history_endpoint_thresholds_match_publisher_defaults(
        client, tmp_path, monkeypatch):
    """When the snapshot file is missing, the response falls back to
    the publisher's DEFAULT_THRESHOLDS so the chart bands still render."""
    from reachy_subconscious_expression_app.wakewords.ambient_noise import (
        DEFAULT_THRESHOLDS,
    )
    # Point both files at non-existent paths so we exercise the fallback.
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_FILE",
        str(tmp_path / "no-snapshot.json"),
    )
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_HISTORY_FILE",
        str(tmp_path / "no-history.jsonl"),
    )
    r = client.get("/ambient_noise/history?since_s=60")
    th = r.json()["thresholds"]
    for k, v in DEFAULT_THRESHOLDS.items():
        assert th[k] == pytest.approx(v)

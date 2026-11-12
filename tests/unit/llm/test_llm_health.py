"""LLM-backend health — outcome recording + snapshot, and the /llm/health route.

The state file is redirected to ``tmp_path`` so nothing touches the real state
dir, and ``configured()`` is monkeypatched so tests never hit the network.
"""

from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.llm import health

_ORIGINAL_CONFIGURED = health.configured


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    # Resolve the state file via the env var (the live isolation seam) rather
    # than the import-time constant, matching how the app + conftest redirect it.
    monkeypatch.setenv("REACHY_LLM_HEALTH_FILE", str(tmp_path / "llm-health.json"))
    health._last_ok.clear()
    # Default: a configured backend, so tests exercise the ok/failing logic
    # rather than the unconfigured short-circuit. Individual tests override.
    monkeypatch.setattr(health, "configured", lambda: {
        "configured": True, "backend": "openai-compat",
        "base_url": "http://x/v1", "model": "large"})


# ---- record_call + tracked -----------------------------------------------

def test_record_call_persists_outcome():
    health.record_call("classify", True, latency_ms=123.0)
    data = json.loads(health._health_file().read_text())
    assert data["classify"]["ok"] is True
    assert data["classify"]["latency_ms"] == 123.0
    assert "ts" in data["classify"]


def test_tracked_records_success_and_failure():
    @health.tracked("classify")
    def ok_call():
        return "value"

    @health.tracked("interpret")
    def none_call():
        return None

    assert ok_call() == "value"
    assert none_call() is None
    snap = health.snapshot()
    by = {f["feature"]: f["status"] for f in snap["features"]}
    assert by["classify"] == "ok"
    assert by["interpret"] == "failing"


def test_tracked_records_then_reraises_exception():
    @health.tracked("expression")
    def boom():
        raise RuntimeError("nope")

    with pytest.raises(RuntimeError):
        boom()
    data = json.loads(health._health_file().read_text())
    assert data["expression"]["ok"] is False
    assert "RuntimeError" in data["expression"]["detail"]


def test_record_call_never_raises_on_bad_file(monkeypatch):
    # A broken state path must not propagate out of a wrapped LLM call — and the
    # in-memory health memory (which drives log-once-on-transition) must still be
    # updated even when the file write fails, so a recovered/failing flip is not
    # lost just because the disk hiccuped.
    monkeypatch.setattr(health, "_health_file", lambda: (_ for _ in ()).throw(OSError()))
    health.record_call("batch", True)  # swallows the OSError
    assert health._last_ok["batch"] is True


# ---- snapshot overall logic ----------------------------------------------

def test_snapshot_unconfigured_overrides_outcomes(monkeypatch):
    monkeypatch.setattr(health, "configured", lambda: {
        "configured": False, "backend": "none", "base_url": None, "model": "large"})
    health.record_call("classify", True)
    assert health.snapshot()["overall"] == "unconfigured"


def test_snapshot_failing_when_any_feature_fails():
    health.record_call("classify", True)
    health.record_call("interpret", False, detail="boom")
    assert health.snapshot()["overall"] == "failing"


def test_snapshot_ok_when_all_recent_succeed():
    health.record_call("classify", True)
    health.record_call("expression", True)
    assert health.snapshot()["overall"] == "ok"


def test_snapshot_unknown_when_no_recent_calls():
    assert health.snapshot()["overall"] == "unknown"


def test_snapshot_treats_stale_outcomes_as_unknown(monkeypatch):
    monkeypatch.setattr(health, "STALE_AFTER_S", 10.0)
    health.record_call("classify", True)
    # Age the recorded outcome past the staleness window.
    data = json.loads(health._health_file().read_text())
    data["classify"]["ts"] = time.time() - 1000
    health._health_file().write_text(json.dumps(data))
    snap = health.snapshot()
    assert snap["overall"] == "unknown"
    by = {f["feature"]: f["status"] for f in snap["features"]}
    assert by["classify"] == "stale"


# ---- the /llm/health route -----------------------------------------------

def test_llm_health_route_returns_snapshot(monkeypatch):
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server

    health.record_call("classify", False, detail="endpoint down")
    r = TestClient(server.app).get("/llm/health")
    assert r.status_code == 200
    body = r.json()
    assert body["overall"] == "failing"
    assert any(f["feature"] == "classify" and f["status"] == "failing"
               for f in body["features"])


def test_configured_probes_local_endpoint(monkeypatch):
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://llm.example:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3.8-27b")

    cfg = _ORIGINAL_CONFIGURED()
    assert cfg["configured"] is True
    assert cfg["is_local"] is True
    assert cfg["backend"] == "local"
    assert cfg["base_url"] == "http://llm.example:8000/v1"
    assert cfg["model"] == "qwen3.8-27b"


def test_configured_probes_cloud_endpoint(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.set_scope("cloud")
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf_test_token")

    cfg = _ORIGINAL_CONFIGURED()
    assert cfg["configured"] is True
    assert cfg["is_local"] is False
    assert cfg["backend"] == "hf-router"

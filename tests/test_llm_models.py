"""M31 — tests for the LLM model catalog + persistence + routes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reachy_subconscious_expression_app import llm_models


def test_curated_catalog_nonempty():
    assert len(llm_models.CURATED_MODELS) > 0


def test_every_curated_entry_has_required_fields():
    for m in llm_models.CURATED_MODELS:
        assert m.id and "/" in m.id   # HF repo-style id
        assert m.label
        assert m.tier in {"fast", "medium", "slow", "reasoning"}
        assert m.latency_ms > 0


def test_every_curated_id_is_unique():
    ids = [m.id for m in llm_models.CURATED_MODELS]
    assert len(ids) == len(set(ids))


def test_default_model_is_in_catalog():
    assert llm_models.is_curated(llm_models.DEFAULT_MODEL_ID)


def test_is_curated_false_for_random_string():
    assert llm_models.is_curated("definitely/not-a-real-model") is False


def test_list_curated_is_json_friendly():
    """Templates use it via tojson; result must be plain-dict serializable."""
    rows = llm_models.list_curated()
    json.dumps(rows)
    assert all(isinstance(r, dict) for r in rows)
    assert all("id" in r and "tier" in r for r in rows)


# ---- persistence ---------------------------------------------------------


def test_read_default_when_no_state(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL_NAME", raising=False)
    out = llm_models.read_current_model(state_path=tmp_path / "no.json")
    assert out == llm_models.DEFAULT_MODEL_ID


def test_write_then_read_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL_NAME", raising=False)
    state = tmp_path / "state.json"
    llm_models.write_current_model("org/my-model", state_path=state)
    assert llm_models.read_current_model(state_path=state) == "org/my-model"


def test_env_overrides_state(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    llm_models.write_current_model("from-state", state_path=state)
    monkeypatch.setenv("MODEL_NAME", "from-env")
    assert llm_models.read_current_model(state_path=state) == "from-env"


def test_unreadable_state_falls_back_to_default(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL_NAME", raising=False)
    state = tmp_path / "broken.json"
    state.write_text("{not json")
    assert llm_models.read_current_model(state_path=state) == llm_models.DEFAULT_MODEL_ID


def test_write_creates_parent_dir(tmp_path):
    deep = tmp_path / "a" / "b" / "c" / "state.json"
    llm_models.write_current_model("ok", state_path=deep)
    assert deep.exists()
    data = json.loads(deep.read_text())
    assert data == {"model_id": "ok"}


# ---- routes --------------------------------------------------------------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    return TestClient(server.app)


@pytest.fixture
def isolated_llm_state(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_models, "DEFAULT_STATE_FILE", tmp_path / "llm.json")
    return tmp_path


def test_backends_route_renders_with_catalog(client, isolated_llm_state):
    r = client.get("/backends")
    assert r.status_code == 200
    # At least the default model id is in the rendered HTML
    assert llm_models.DEFAULT_MODEL_ID in r.text
    # Tier labels render
    for tier in ("fast tier", "medium tier", "slow tier", "reasoning tier"):
        assert tier in r.text


def test_set_model_persists_via_route(client, isolated_llm_state):
    r = client.post("/backends/model", data={"model_id": "org/custom-model"})
    assert r.json() == {"ok": True, "model_id": "org/custom-model", "curated": False}
    assert llm_models.read_current_model() == "org/custom-model"


def test_set_curated_model_marked_as_curated(client, isolated_llm_state):
    cur = llm_models.DEFAULT_MODEL_ID
    r = client.post("/backends/model", data={"model_id": cur})
    assert r.json()["curated"] is True


def test_set_empty_model_id_returns_400(client, isolated_llm_state):
    r = client.post("/backends/model", data={"model_id": "   "})
    assert r.status_code == 400


def test_test_route_400_when_no_hf_token(client, isolated_llm_state, monkeypatch, tmp_path):
    """If ~/.cache/huggingface/token doesn't exist, test route should refuse."""
    # Redirect $HOME so the token file lookup misses
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "fake-home")
    r = client.post("/backends/model/test", data={"model_id": "any/model"})
    assert r.status_code == 400
    assert "no HF token" in r.json()["error"]

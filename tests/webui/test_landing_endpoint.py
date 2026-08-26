"""Contract tests for `GET /api` — the M49.3 self-describing landing endpoint.

What this endpoint promises (and what these tests pin down):

* One HTTP call replaces 5+ exploratory GETs. Top-level keys must be stable
  so external agents can rely on the shape.
* Every `docs.*` link must actually resolve on the same server — broken
  pointers would defeat the discoverability story.
* `status.queue.pending` must match `GET /notify/pending` so the two
  surfaces agree at a single moment in time.
* Sub-block isolation: if one status helper raises, that block becomes
  `null` and the response still returns 200. Same contract as `/state`.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server, landing


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Isolated client: redirect persona + notification queue files to
    tmp_path so the landing endpoint reads from a clean slate and tests
    don't trip over /tmp/ leftovers from earlier runs."""
    monkeypatch.setenv("REACHY_CURRENT_PERSONA_FILE", str(tmp_path / "current.txt"))
    monkeypatch.setenv("REACHY_NOTIFICATIONS_PATH", str(tmp_path / "notify.jsonl"))
    monkeypatch.delenv("MQTT_HOST", raising=False)
    from reachy_subconscious_expression_app import notifications as _n
    _n._reset_default_queue_for_testing()
    return TestClient(server.app)


# ---- shape -------------------------------------------------------------

_EXPECTED_TOP_LEVEL = {
    "service", "version", "started_at", "uptime_s",
    "docs", "auth", "categories", "status", "tip",
}


def test_api_returns_200(client):
    r = client.get("/api")
    assert r.status_code == 200


def test_api_has_all_top_level_keys(client):
    r = client.get("/api")
    body = r.json()
    missing = _EXPECTED_TOP_LEVEL - set(body.keys())
    assert not missing, f"missing top-level keys: {sorted(missing)}"


def test_api_service_and_version_strings(client):
    body = client.get("/api").json()
    assert body["service"] == "reachy-subconscious-expression"
    assert isinstance(body["version"], str) and body["version"]


def test_api_started_at_is_iso_string_and_uptime_nonneg(client):
    body = client.get("/api").json()
    assert isinstance(body["started_at"], str) and "T" in body["started_at"]
    assert isinstance(body["uptime_s"], int) and body["uptime_s"] >= 0


def test_api_auth_block_announces_no_scheme(client):
    """Phase-1 contract: no auth, bind to LAN. M49 phase-2 will tier this."""
    auth = client.get("/api").json()["auth"]
    assert auth["scheme"] == "none"
    assert "LAN" in auth["note"]


# ---- docs links --------------------------------------------------------

def test_api_docs_block_lists_the_expected_keys(client):
    docs = client.get("/api").json()["docs"]
    for k in ("openapi", "swagger", "redoc", "vocabulary", "websocket_state"):
        assert k in docs, f"docs.{k} missing"


def test_api_docs_openapi_link_resolves(client):
    """The single most important link in the discoverability chain — if
    `docs.openapi` 404s, every downstream agent fails on the next hop."""
    body = client.get("/api").json()
    openapi_url = body["docs"]["openapi"]
    r = client.get(openapi_url)
    assert r.status_code == 200
    assert r.json().get("openapi"), "openapi.json missing 'openapi' top-level key"


def test_api_docs_vocabulary_link_resolves(client):
    body = client.get("/api").json()
    r = client.get(body["docs"]["vocabulary"])
    assert r.status_code == 200
    # Should have at least the urgency enum.
    assert "urgency" in r.json()


# ---- categories --------------------------------------------------------

def test_api_categories_block_groups_notify_routes(client):
    body = client.get("/api").json()
    cats = body["categories"]
    assert isinstance(cats, dict) and cats
    # Notifications is the most fan-out-y category and must be present.
    assert "notifications" in cats
    notify_paths = cats["notifications"]
    assert "/notify" in notify_paths
    assert any(p.startswith("/notify/") for p in notify_paths)


def test_api_categories_block_includes_personas(client):
    cats = client.get("/api").json()["categories"]
    assert "personas" in cats
    assert "/personas/current" in cats["personas"]


def test_api_categories_does_not_leak_openapi_tooling(client):
    """The `docs` block already covers /openapi.json + /docs + /redoc;
    those shouldn't double-up in the categories listing."""
    cats = client.get("/api").json()["categories"]
    for paths in cats.values():
        for p in paths:
            assert not p.startswith("/openapi"), f"openapi leaked into categories: {p}"
            assert p not in ("/docs", "/redoc"), f"swagger UI leaked: {p}"


# ---- status block ------------------------------------------------------

def test_api_status_queue_pending_matches_notify_pending(client):
    """The two surfaces must agree at a single moment. If they ever
    diverge, agents that consult `/api` for an overview and `/notify/pending`
    for details will see two different counts and panic."""
    landing_body = client.get("/api").json()
    pending_body = client.get("/notify/pending").json()
    assert landing_body["status"]["queue"] is not None
    assert landing_body["status"]["queue"]["pending"] == pending_body["count"]


def test_api_status_queue_reports_jsonl_backend_by_default(client):
    """MQTT_HOST is unset in the fixture, so the queue is always JSONL."""
    q = client.get("/api").json()["status"]["queue"]
    assert q is not None
    assert q["backend"] == "jsonl"


def test_api_status_current_persona_present(client):
    persona = client.get("/api").json()["status"]["current_persona"]
    assert persona is not None
    assert "id" in persona and "display_name" in persona


def test_api_status_quiet_mode_shape(client):
    q = client.get("/api").json()["status"]["quiet_mode"]
    assert q is not None
    assert "active" in q and "ends_at" in q
    assert isinstance(q["active"], bool)


def test_api_status_intro_pool_mode_is_string(client):
    mode = client.get("/api").json()["status"]["intro_pool_mode"]
    # Default is "by_source"; any of the documented modes is fine.
    assert isinstance(mode, str) and mode


def test_api_status_awake_follows_guardian_lifecycle(client, tmp_path, monkeypatch):
    """status.awake is lifecycle, not motor-file freshness."""
    from reachy_subconscious_expression_app.core import live_contracts
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    live_contracts.write_guardian_state("SLEEPING", wake_word_armed=True)
    assert client.get("/api").json()["status"]["awake"] is False
    live_contracts.write_guardian_state("IDLE", wake_word_armed=True)
    assert client.get("/api").json()["status"]["awake"] is True
    live_contracts.write_guardian_state("LISTENING", wake_word_armed=True)
    assert client.get("/api").json()["status"]["awake"] is True


# ---- sub-block failure isolation ---------------------------------------

def test_api_returns_200_when_persona_helper_raises(client, monkeypatch):
    """The single most important property: a broken status helper turns
    its block into null, never a 500. Mirrors the /state contract."""
    def _boom():
        raise RuntimeError("simulated persona failure")
    monkeypatch.setattr(landing, "_build_persona", _boom)

    r = client.get("/api")
    assert r.status_code == 200
    body = r.json()
    # Targeted block becomes null...
    assert body["status"]["current_persona"] is None
    # ...other blocks still rendered.
    assert body["status"]["queue"] is not None
    # Top-level keys all still present.
    assert _EXPECTED_TOP_LEVEL <= set(body.keys())


def test_api_returns_200_when_queue_helper_raises(client, monkeypatch):
    """Second failure-isolation case: queue stats die → block null, rest ok."""
    def _boom():
        raise RuntimeError("simulated queue failure")
    monkeypatch.setattr(landing, "_build_queue", _boom)

    r = client.get("/api")
    assert r.status_code == 200
    body = r.json()
    assert body["status"]["queue"] is None
    # Persona block (a different helper) is unaffected.
    assert body["status"]["current_persona"] is not None


# ---- Pydantic model surfaces in OpenAPI -------------------------------

def test_landing_response_model_is_in_openapi_components(client):
    """The `LandingResponse` model must show up in the OpenAPI schema so
    generated clients see the full shape, not a generic dict."""
    schema = client.get("/openapi.json").json()
    components = schema.get("components", {}).get("schemas", {})
    assert "LandingResponse" in components
    props = components["LandingResponse"]["properties"]
    assert _EXPECTED_TOP_LEVEL <= set(props.keys())

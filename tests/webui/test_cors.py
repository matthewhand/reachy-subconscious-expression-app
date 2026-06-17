"""M49.9 — CORS middleware tests.

The default (no `REACHY_CORS_ORIGINS` set) is empty allow-list → no
cross-origin request gets an Access-Control-Allow-Origin header back,
which is what blocks family-laptop CSRF via a malicious tab.
Whitelisting an origin (e.g. the HA URL) opens that origin only.
"""

from __future__ import annotations

import importlib

import pytest


@pytest.fixture
def make_client(monkeypatch):
    """Factory — re-import the server module with a fresh env so the
    CORS middleware reads the new REACHY_CORS_ORIGINS value at app
    construction time. (Starlette's CORSMiddleware snapshots the list
    when the app starts, so we can't just monkeypatch the env after.)"""
    from fastapi.testclient import TestClient

    def _make(origins: str = ""):
        monkeypatch.setenv("REACHY_CORS_ORIGINS", origins)
        # Reload the server module so CORSMiddleware re-reads the env.
        from reachy_subconscious_expression_app.webui import server as _server
        importlib.reload(_server)
        return TestClient(_server.app)

    return _make


def test_no_cors_header_for_unconfigured_origin(make_client):
    """Default config (empty allow_origins): a request with an Origin
    header from a non-whitelisted site must NOT come back with
    Access-Control-Allow-Origin."""
    client = make_client("")
    r = client.get("/health", headers={"Origin": "http://evil.example.com"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in {h.lower() for h in r.headers}


def test_whitelisted_origin_gets_cors_header(make_client):
    client = make_client("http://homeassistant.local:8123")
    r = client.get(
        "/health",
        headers={"Origin": "http://homeassistant.local:8123"},
    )
    assert r.status_code == 200
    aco = r.headers.get("access-control-allow-origin")
    assert aco == "http://homeassistant.local:8123"


def test_non_whitelisted_origin_blocked_even_with_other_whitelist(make_client):
    """One origin whitelisted, a different one should still get nothing."""
    client = make_client("http://homeassistant.local:8123")
    r = client.get("/health", headers={"Origin": "http://evil.example.com"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in {h.lower() for h in r.headers}


def test_preflight_options_204_for_whitelisted(make_client):
    """OPTIONS preflight from a whitelisted origin returns 200/204 with
    the Allow-Methods + Allow-Origin headers set."""
    client = make_client("http://homeassistant.local:8123")
    r = client.options(
        "/notify",
        headers={
            "Origin": "http://homeassistant.local:8123",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert r.status_code in (200, 204)
    assert r.headers.get("access-control-allow-origin") == "http://homeassistant.local:8123"
    methods = (r.headers.get("access-control-allow-methods") or "").upper()
    assert "POST" in methods


def test_comma_separated_origins(make_client):
    client = make_client("http://homeassistant.local:8123,http://homeassistant.local")
    r1 = client.get(
        "/health",
        headers={"Origin": "http://homeassistant.local"},
    )
    assert r1.headers.get("access-control-allow-origin") == "http://homeassistant.local"
    r2 = client.get(
        "/health",
        headers={"Origin": "http://homeassistant.local:8123"},
    )
    assert r2.headers.get("access-control-allow-origin") == "http://homeassistant.local:8123"

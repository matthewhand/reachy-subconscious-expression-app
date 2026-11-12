"""Issue #56 — WebUI auth hardening.

* C3: household speech (/transcript), live state (/state, /ws/state,
  /ws/joints), /config, /glance and the API docs are family-tier.
* C4: the token leaves the URL. The first HTML navigation with ?token= is
  redirected to the same URL without it plus an HttpOnly SameSite=Strict
  cookie, and the access log is scrubbed.
* C5: constant-time compare; a loopback peer carrying proxy headers is not
  treated as on-box.
"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount
from starlette.websockets import WebSocketDisconnect

from reachy_subconscious_expression_app.webui import auth as auth_mod
from reachy_subconscious_expression_app.webui import server

LAN = ("192.0.2.5", 12345)
TOKEN = "fam-token-56"
HTML = {"accept": "text/html,application/xhtml+xml", "sec-fetch-mode": "navigate"}


@pytest.fixture
def enforce(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", TOKEN)


@pytest.fixture
def lan():
    return TestClient(server.app, client=LAN)


@pytest.mark.parametrize("path", [
    "/transcript", "/state", "/config", "/glance", "/docs", "/openapi.json",
    "/redoc",
])
def test_sensitive_routes_are_family_tier(enforce, lan, path):
    assert lan.get(path, follow_redirects=False).status_code == 401
    r = lan.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200, (path, r.status_code)


# Public reads are limited to the home redirect, health probe and discovery
# catalogs. The static mount contains the WebUI's bundled assets.
_PUBLIC_HTTP = {
    ("GET", "/"),
    ("GET", "/health"),
    ("GET", "/notify/vocabulary"),
    ("GET", "/notify/queue_backend"),
    ("GET", "/primitives"),
    ("GET", "/primitives/by_mood/{category}"),
    ("GET", "/robot-3d/mesh-index"),
}
_AUTHENTICATED_WS = ("/ws/state", "/ws/joints")


def _routes(router):
    for route in router.routes:
        # FastAPI versions with lazy include_router retain nested routers.
        nested = getattr(route, "original_router", None)
        if nested is None:
            yield route
        else:
            yield from _routes(nested)


def test_live_routes_have_auth_or_a_reviewed_public_exception():
    unchecked = set()
    websockets = set()
    mounts = set()
    for route in _routes(server.app.router):
        if isinstance(route, APIRoute):
            if not any(
                getattr(dep.call, "__module__", None) == auth_mod.__name__
                and getattr(dep.call, "__name__", "") in {"require_tier_family", "require_tier_admin"}
                for dep in route.dependant.dependencies
            ):
                unchecked.update((method, route.path) for method in route.methods)
        elif isinstance(route, APIWebSocketRoute):
            websockets.add(route.path)
        elif isinstance(route, Mount):
            assert isinstance(route.app, StaticFiles)
            mounts.add(route.path)
        else:
            pytest.fail(f"Unreviewed WebUI route type: {route!r}")
    assert unchecked == _PUBLIC_HTTP
    assert websockets == set(_AUTHENTICATED_WS)
    assert mounts == {"/static"}


@pytest.mark.parametrize("path", [
    "/api", "/ambient_noise/thresholds", "/autosleep", "/audio/normalize",
    "/audio/volume", "/night_volume", "/power", "/boot_mode", "/listening",
    "/boot_chime", "/antenna", "/control/conversation", "/config/tts_enabled",
    "/config/nonexistent", "/llm/health", "/primitives/animation_audio",
    "/primitives/recency",
])
def test_operator_reads_reject_unauthenticated_lan_requests(enforce, lan, path):
    response = lan.get(path, follow_redirects=False)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_api_landing_advertises_bearer_auth_in_enforce_mode(enforce, lan):
    response = lan.get("/api", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json()["auth"]["scheme"] == "bearer"


@pytest.mark.parametrize("path", _AUTHENTICATED_WS)
def test_websockets_require_auth(enforce, lan, path):
    with pytest.raises(WebSocketDisconnect) as ei:
        with lan.websocket_connect(path) as ws:
            ws.receive_json()
    assert ei.value.code == 1008
    with lan.websocket_connect(f"{path}?token={TOKEN}") as ws:
        assert isinstance(ws.receive_json(), dict)


def test_websocket_accepts_auth_cookie(enforce, lan):
    lan.cookies.set(auth_mod.COOKIE_NAME, TOKEN)
    with lan.websocket_connect("/ws/state") as ws:
        assert "signals" in ws.receive_json()


def test_query_token_navigation_redirects_to_clean_url_with_cookie(enforce, lan):
    r = lan.get(f"/glance?mode=sleep&token={TOKEN}", headers=HTML,
                follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/glance?mode=sleep"
    assert TOKEN not in r.headers["location"]
    sc = r.headers["set-cookie"].lower()
    assert auth_mod.COOKIE_NAME in sc and "httponly" in sc
    assert "samesite=strict" in sc
    assert r.headers["referrer-policy"] == "no-referrer"
    # The browser now authenticates with the cookie alone.
    r2 = lan.get("/glance?mode=sleep", headers=HTML)
    assert r2.status_code == 200
    assert lan.get("/transcript").status_code == 200


def test_wrong_query_token_is_not_redirected_or_cookied(enforce, lan):
    r = lan.get("/glance?token=nope", headers=HTML, follow_redirects=False)
    assert r.status_code == 401
    assert "set-cookie" not in r.headers


def test_api_query_token_still_works_without_redirect(enforce, lan):
    """Scripts (HA rest_command) keep ?token= — no redirect for non-HTML."""
    r = lan.get(f"/state?token={TOKEN}", follow_redirects=False)
    assert r.status_code == 200
    assert "set-cookie" not in r.headers


def test_referrer_policy_header_on_pages(enforce, lan):
    r = lan.get("/health")
    assert r.headers.get("referrer-policy") == "same-origin"


def test_access_log_token_is_redacted():
    rec = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("192.0.2.5:1", "GET", f"/lab?token={TOKEN}&x=1", "1.1", 200), None)
    assert auth_mod.TokenRedactFilter().filter(rec) is True
    msg = rec.getMessage()
    assert TOKEN not in msg and "token=***" in msg and "x=1" in msg


def test_redaction_is_installed_on_uvicorn_access_logger():
    lg = logging.getLogger("uvicorn.access")
    assert any(isinstance(f, auth_mod.TokenRedactFilter) for f in lg.filters)


def test_redact_token_variants():
    r = auth_mod.redact_token
    assert r("/x?token=abc") == "/x?token=***"
    assert r("/x?a=1&token=abc&b=2") == "/x?a=1&token=***&b=2"
    assert r("no secrets here") == "no secrets here"


def test_tokens_equal_uses_compare_digest(monkeypatch):
    seen = []
    real = auth_mod.hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(auth_mod.hmac, "compare_digest", spy)
    assert auth_mod.tokens_equal("abc", "abc")
    assert not auth_mod.tokens_equal("abc", "abd")
    assert not auth_mod.tokens_equal("", "abc")
    assert not auth_mod.tokens_equal("abc", None)
    assert len(seen) == 2


def test_loopback_with_proxy_headers_is_not_on_box(enforce):
    c = TestClient(server.app, client=("127.0.0.1", 5555))
    assert c.get("/transcript").status_code == 200          # on-box curl
    r = c.get("/transcript", headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code == 401                              # proxied LAN client

"""Private, off-robot acceptance of the split WebUI's shared contracts."""
from __future__ import annotations

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server, voice_route
from reachy_subconscious_expression_app.webui.routers import ws
from reachy_subconscious_expression_app.webui.routers.split import PAGES


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "test-family-only")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "test-admin-only")
    monkeypatch.delenv("REACHY_WEBUI_HOME", raising=False)
    return TestClient(server.app, client=("viewer.invalid", 40320), follow_redirects=False)


def test_new_views_require_family_and_cannot_select_templates(browser):
    for prefix, sections in PAGES.items():
        for suffix in ("", *("/" + s for s in sections)):
            assert browser.get(prefix + suffix).status_code == 401
    assert browser.get("/workbench").status_code == 401
    browser.headers["Authorization"] = "Bearer test-family-only"
    assert browser.get("/workbench").headers["location"] == "/workbench/operations"
    assert browser.get("/companion/admin").status_code == 404
    assert browser.get("/workbench/studio/credentials").status_code == 404
    view = browser.get("/companion?app_id=operations&section=security&is_admin=true")
    assert 'data-app="companion" data-section="home"' in view.text
    assert "no-store" in view.headers["cache-control"]
    assert "microphone=()" in view.headers["permissions-policy"]


def test_rollout_preserves_bookmarks_and_session_without_embedding_credentials(browser, monkeypatch):
    assert browser.get("/").headers["location"] == "/glance"
    monkeypatch.setenv("REACHY_WEBUI_HOME", "companion")
    assert browser.get("/?mode=sleep").headers["location"] == "/glance?mode=sleep"
    browser.headers["Accept"] = "text/html"
    start = browser.get("/?theme=light&token=test-family-only")
    assert start.status_code == 303
    assert start.headers["location"] == "/?theme=light"
    assert "httponly" in start.headers["set-cookie"].lower()
    redirect = browser.get(start.headers["location"])
    assert redirect.headers["location"] == "/companion?theme=light"
    for path in (redirect.headers["location"], "/workbench/studio", "/workbench/operations"):
        view = browser.get(path)
        assert view.status_code == 200
        assert "test-family-only" not in view.text
    assert browser.get("/credentials").status_code == 401
    monkeypatch.delenv("REACHY_WEBUI_HOME")
    assert browser.get("/").headers["location"] == "/glance"


@pytest.mark.parametrize("data,active,reason", [
    (None, None, None),
    ({"worker_status": "pipecat_connected", "voice_path": "pipecat"}, "Pipecat", None),
    ({"worker_status": "pipecat_idle", "voice_path": "pipecat"}, None, None),
    ({"worker_status": "pipecat_connected", "voice_path": "haru"}, None, None),
    ({"worker_status": "haru_connected"}, "Haru", None),
    ({"worker_status": "haru_idle"}, None, None),
    ({"worker_status": "haru_connecting"}, None, "Connecting to Haru"),
    ({"worker_status": "haru_connected", "updated_at": 30}, None, None),
    ({"worker_status": "haru_connecting", "updated_at": 30, "pid": 42}, None, None),
    ({"worker_status": "haru_connected", "updated_at": 30, "pid": 0}, None, None),
    ({"worker_status": "haru_connected", "updated_at": 30, "pid": True}, None, None),
    ({"worker_status": "haru_connected", "updated_at": "-inf", "pid": 42}, None, None),
    ({"worker_status": "haru_connected", "pipeline_error": "private"}, None, None),
    ({"worker_status": "haru_connected", "updated_at": 101}, None, None),
    ({"worker_status": "haru_connected", "updated_at": "nan"}, None, None),
    ({"worker_status": "haru_connected", "reason": "stale"}, None, None),
    ({"worker_status": "fallback_connected", "voice_path": "gpt_live"}, "GPT-Live", "Haru failed"),
    ({"worker_status": "haru_connected", "voice_path": "gpt_live"}, None, None),
    ({"worker_status": "untrusted", "reason": "private"}, None, None),
    ({"voice_path": "pipecat", "reason": "live"}, "Pipecat", None),
    ({"voice_path": "pipecat", "reason": "live", "pipeline_error": "private"}, None, None),
    ({"voice_path": "unknown", "reason": "live"}, None, None),
])
def test_voice_projection(monkeypatch, data, active, reason):
    record = None if data is None else {"updated_at": 99, "voice_path": "haru", **data}
    monkeypatch.setattr(voice_route, "time", Mock(time=lambda: 100))
    monkeypatch.setattr(voice_route.live_contracts, "voice_path_stale_s", lambda: 60)
    monkeypatch.setattr(voice_route.live_contracts, "read_voice_path", lambda: record)
    monkeypatch.setattr(voice_route.user_settings, "get", lambda key: "pipecat_fast")
    assert voice_route.voice_route() == {
        "preferred": "Pipecat", "active": active, "reason": reason, "latency_ms": None,
    }


def test_split_socket_adds_only_opt_in_summary(browser, monkeypatch):
    # Never let socket readers visit daemon, media, transcript or state.
    for name in vars(server):
        if name.startswith("_state_") and callable(getattr(server, name)):
            monkeypatch.setattr(server, name, lambda: None)
    monkeypatch.setattr(ws.src, "signals_snapshot", lambda: {})
    monkeypatch.setattr(ws.src, "current_milestone", lambda: None)
    monkeypatch.setattr(ws, "_diary_recent_safe", lambda: [])
    route = {"preferred": "Pipecat", "active": "Haru", "reason": None, "latency_ms": None}
    monkeypatch.setattr(ws, "voice_route", lambda: route)
    headers = {"Authorization": "Bearer test-family-only"}
    with browser.websocket_connect("/ws/state", headers=headers) as socket:
        assert "voice_route" not in socket.receive_json()
    with browser.websocket_connect("/ws/state?view=split", headers=headers) as socket:
        assert socket.receive_json()["voice_route"] == route


@pytest.mark.parametrize("path,status,expected,ended", [
    ("haru", "haru_connected", "Haru", "haru_idle"),
    ("pipecat", "pipecat_connected", "Pipecat", "pipecat_idle"),
    ("gpt_live", "fallback_connected", "GPT-Live", "fallback_ended"),
    ("haru", None, "Haru", None),
])
def test_long_voice_session_lifecycle(tmp_path, monkeypatch, path, status, expected, ended):
    """Use the real file reader with a living test writer, then end the call."""
    import time

    contracts = voice_route.live_contracts
    file = tmp_path / "voice.json"
    monkeypatch.setattr(contracts, "voice_path_file", lambda: file)
    monkeypatch.setattr(contracts, "voice_path_stale_s", lambda: 60)
    monkeypatch.setattr(voice_route.user_settings, "get", lambda key: "local")
    for age in (1, 90):
        assert contracts.write_voice_path(path, reason="live", worker_status=status,
                                          updated_at=time.time() - age)
        assert voice_route.voice_route()["active"] == expected
    if ended:
        assert contracts.write_voice_path(path, worker_status=ended)
    else:
        contracts.clear_voice_path()
    assert voice_route.voice_route()["active"] is None
    monkeypatch.setattr(contracts, "_voice_path_pid_alive", lambda pid: False)
    assert contracts.write_voice_path(path, reason="live", worker_status=status)
    assert voice_route.voice_route()["active"] is None

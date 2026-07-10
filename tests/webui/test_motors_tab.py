"""Motors controls folded under Operating Mode Puppet + /motor_locks snapshot."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui.routers import motors as motors_router


@pytest.fixture
def client():
    return TestClient(server.app)


def test_motors_url_redirects_to_puppet(client):
    """Legacy /motors bookmarks land on Operating Mode Puppet."""
    r = client.get("/motors", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/glance?mode=puppet"


def test_motors_not_in_top_nav(client):
    """Top nav must not link the retired Motors tab."""
    r = client.get("/overview")
    assert 'href="/motors"' not in r.text


def test_puppet_panel_has_motor_controls(client):
    """Motor direct actions live under Puppet specifics."""
    html = client.get("/glance?mode=puppet").text
    assert 'data-testid="panel-puppet"' in html
    assert 'data-testid="puppet-motors"' in html
    assert 'data-testid="simulate-wake-btn"' in html
    assert 'data-testid="simulate-text-btn"' in html
    assert 'data-testid="puppet-reset-head"' in html
    assert 'data-testid="puppet-stand"' in html
    assert 'href="/settings"' in html


def test_motor_locks_endpoint_shape(client):
    r = client.get("/motor_locks")
    assert r.status_code == 200
    b = r.json()
    assert set(b) >= {"mode", "guard_engaged", "groups"}
    assert set(b["groups"]) == {"base", "head", "antenna"}
    for g in b["groups"].values():
        assert set(g) == {"owner", "state"}
        assert g["state"] in {"driving", "locked", "disabled"}


def test_snapshot_reflects_guard(monkeypatch):
    """When guard is engaged the base is locked to the patrol and driving."""
    from reachy_subconscious_expression_app.core import live_contracts
    from reachy_subconscious_expression_app.subconscious import motor_state
    monkeypatch.setattr(live_contracts, "read_guardian_state",
                        lambda *a, **k: {"state": "IDLE", "guard_mode_engaged": True})
    monkeypatch.setattr(motor_state, "read_state",
                        lambda *a, **k: {"current_primitive": None})
    snap = motors_router.motor_locks_snapshot()
    assert snap["mode"] == "guard"
    assert snap["groups"]["base"] == {"owner": "patrol", "state": "driving"}
    assert snap["groups"]["head"]["owner"] == "patrol"


def test_snapshot_reflects_sleep(monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts
    from reachy_subconscious_expression_app.subconscious import motor_state
    monkeypatch.setattr(live_contracts, "read_guardian_state",
                        lambda *a, **k: {"state": "SLEEPING", "guard_mode_engaged": False})
    monkeypatch.setattr(motor_state, "read_state", lambda *a, **k: None)
    snap = motors_router.motor_locks_snapshot()
    assert snap["mode"] == "sleep"
    assert all(v["state"] == "disabled" for v in snap["groups"].values())

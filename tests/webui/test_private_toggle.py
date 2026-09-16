"""Topbar Private toggle — onboard vs off-device network services."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


def test_topbar_has_private_toggle_not_lan_badge():
    html = Path("reachy_subconscious_expression_app/webui/templates/base.html").read_text()
    assert 'data-testid="topbar-private"' in html
    assert "togglePrivate()" in html
    assert "/control/private" in html
    assert "100% Local" not in html
    assert "topbar-active-stack" not in html


def test_private_get_and_post(client, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.conscious import conv_saas_upgrade_tool as saas
    monkeypatch.setenv("REACHY_PROVIDER_MODE_FILE", str(tmp_path / "pm.json"))
    monkeypatch.setenv("CONVERSATION_BACKEND", "huggingface")
    monkeypatch.setattr(saas, "upgrade_to_saas", lambda: {"status": "ok", "mode": "saas"})
    monkeypatch.setattr(saas, "downgrade_to_onboard", lambda: {"status": "ok", "mode": "onboard"})
    r = client.get("/control/private")
    assert r.status_code == 200
    assert "enabled" in r.json()
    off = client.post("/control/private", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["ok"] is True
    on = client.post("/control/private", json={"enabled": True})
    assert on.status_code == 200
    assert on.json()["ok"] is True


@pytest.fixture
def client():
    return TestClient(server.app)

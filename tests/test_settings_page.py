"""Tests for the consolidated Settings page (non-destructive first cut)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


def test_settings_page_renders(client):
    r = client.get("/settings")
    assert r.status_code == 200
    assert "Configuration areas" in r.text
    assert "Quick toggles" in r.text
    # pulls registry settings from the unified config API
    assert "/config" in r.text


def test_settings_links_to_config_tabs(client):
    r = client.get("/settings")
    for slug in ("backends", "voice", "personas", "wake_words", "credentials",
                 "prompts", "tools", "skills", "agents", "mcp_bridges"):
        assert f'href="/{slug}"' in r.text, f"missing link to /{slug}"


def test_settings_button_present_on_every_page(client):
    """The Settings button lives in base.html's header, so it's one click away
    from any tab (mirrors the e-stop)."""
    for path in ("/overview", "/signals", "/diary", "/guard"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="topbar-settings"' in r.text
        assert 'href="/settings"' in r.text


def test_existing_config_tabs_still_work(client):
    """Non-destructive: the per-area tabs are untouched and still render."""
    for path in ("/backends", "/voice", "/personas", "/behaviours"):
        assert client.get(path).status_code == 200

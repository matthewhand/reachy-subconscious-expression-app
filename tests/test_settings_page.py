"""Tests for the Settings area: the `/settings` Behaviour page, the
settings sub-navigation, and the Behaviours-tab redirect."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


def test_settings_page_renders_behaviour_section(client):
    """`/settings` is the Behaviour section: the registry-driven settings
    cards plus the timed quiet-mode panel."""
    r = client.get("/settings")
    assert r.status_code == 200
    # registry cards pull from the unified config API
    assert "/config" in r.text
    assert "'setting-' + s.key" in r.text
    # the generic renderer covers choice fields + reset-to-default (the
    # notification-LLM toggles are plain registry settings now)
    assert "f.type === 'choice'" in r.text
    assert "s.key + '-reset'" in r.text
    # quiet mode lives here (one home), with its timed-window controls —
    # the only remaining bespoke /notify panel
    assert "Quiet mode" in r.text
    assert 'data-testid="quiet-enable"' in r.text
    assert 'data-testid="quiet-minutes"' in r.text
    assert "/notify/quiet" in r.text
    # the bespoke LLM panels are gone (registry cards render them instead)
    assert "/notify/batch_summary_llm" not in r.text
    assert "/notify/interpret_mode" not in r.text
    assert "/notify/intro_pool_mode" not in r.text


def test_settings_subnav_lists_every_section(client):
    """The settings sub-nav (base.html, gated on in_settings) links every
    configuration section."""
    r = client.get("/settings")
    assert 'data-testid="settings-subnav"' in r.text
    for slug in ("backends", "voice", "prompts", "personas", "wake_words",
                 "credentials", "tools", "skills", "agents", "mcp_bridges"):
        assert f'data-testid="settings-link-{slug}"' in r.text, slug


def test_subnav_present_on_config_sections_only(client):
    """Config sections render the sub-nav and highlight the Settings tab;
    Live tabs don't carry the sub-nav."""
    r = client.get("/voice")
    assert r.status_code == 200
    assert 'data-testid="settings-subnav"' in r.text
    for path in ("/overview", "/signals", "/motors", "/diary"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="settings-subnav"' not in r.text, path


def test_top_nav_is_six_tabs(client):
    """Live tabs + the single Settings tab; the old Configure/Extend tab
    rows are gone from the top nav."""
    r = client.get("/overview")
    assert r.status_code == 200
    for slug in ("overview", "signals", "guard", "motors", "diary", "settings"):
        assert f'href="/{slug}"' in r.text, slug
    # old top-level config tabs no longer in the main nav (no sub-nav here)
    assert 'data-testid="settings-subnav"' not in r.text
    assert 'href="/behaviours"' not in r.text
    assert 'href="/backends"' not in r.text


def test_settings_button_present_on_every_page(client):
    """The Settings button lives in base.html's header, so it's one click away
    from any tab (mirrors the e-stop)."""
    for path in ("/overview", "/signals", "/diary", "/guard"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="topbar-settings"' in r.text
        assert 'href="/settings"' in r.text


def test_behaviours_redirects_to_settings(client):
    """The Behaviours tab folded into Settings; the old URL redirects so
    bookmarks keep working."""
    r = client.get("/behaviours", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/settings"
    # and following it lands on the Behaviour section
    r = client.get("/behaviours")
    assert r.status_code == 200
    assert "Quiet mode" in r.text


def test_config_sections_still_work(client):
    """The per-area section routes are untouched and still render."""
    for path in ("/backends", "/voice", "/personas", "/wake_words",
                 "/credentials", "/prompts", "/tools", "/skills",
                 "/agents", "/mcp_bridges"):
        assert client.get(path).status_code == 200, path

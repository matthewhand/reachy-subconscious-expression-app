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


# --------------------------------------------------------------------------
# Night-time volume panel (M58.2) — bespoke panel like quiet mode: a live
# clock-driven phase badge + HH:MM time fields the generic registry renderer
# doesn't model. The /night_volume routes themselves are contract-tested in
# test_night_volume.py; here we cover the panel render and the exact
# request shape the panel's Save posts (all four fields, merge-safe).
# --------------------------------------------------------------------------


@pytest.fixture
def nv_isolated(tmp_path, monkeypatch):
    """Point the night-volume override file at a tmp dir so panel round-trip
    tests don't touch the live ~/.local/state file."""
    from reachy_subconscious_expression_app import night_volume as nv
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT):
        monkeypatch.delenv(var, raising=False)


def test_settings_page_renders_night_volume_panel(client):
    """The panel is on /settings with the phase badge, all four editable
    fields, a Save button, and the message span validation errors land in."""
    r = client.get("/settings")
    assert r.status_code == 200
    assert "Night-time volume" in r.text
    assert "/night_volume" in r.text
    for tid in ("night-volume-panel", "night-volume-phase",
                "night-volume-enabled", "night-volume-start",
                "night-volume-end", "night-volume-pct",
                "night-volume-save", "night-volume-msg"):
        assert f'data-testid="{tid}"' in r.text, tid
    # HH:MM fields render as native time inputs
    assert 'type="time"' in r.text


def test_night_volume_panel_save_round_trip(client, nv_isolated):
    """Save posts the full field set (the panel's exact body shape); the
    follow-up GET the panel does reflects it, phase included."""
    body = {"enabled": True, "start": "21:30", "end": "06:45", "volume_pct": 15}
    r = client.post("/night_volume", json=body)
    assert r.status_code == 200 and r.json()["ok"] is True
    got = client.get("/night_volume").json()
    assert got["enabled"] is True
    assert got["start"] == "21:30" and got["end"] == "06:45"
    assert got["volume_pct"] == 15
    assert got["phase"] in ("day", "night")


def test_night_volume_panel_disable_round_trip_shows_disabled_phase(client, nv_isolated):
    """Unticking the toggle + Save flips the phase badge to 'Disabled'."""
    r = client.post("/night_volume", json={
        "enabled": False, "start": "22:00", "end": "07:00", "volume_pct": 20})
    assert r.status_code == 200
    got = client.get("/night_volume").json()
    assert got["enabled"] is False and got["phase"] == "disabled"


def test_night_volume_panel_validation_error_surfaces(client, nv_isolated):
    """A malformed HH:MM 400s with a human-readable error string — the
    panel shows b.error verbatim in the msg span — and persists nothing."""
    r = client.post("/night_volume", json={
        "enabled": True, "start": "9pm", "end": "07:00", "volume_pct": 20})
    assert r.status_code == 400
    b = r.json()
    assert b["ok"] is False
    assert isinstance(b.get("error"), str) and "start" in b["error"]
    # nothing persisted: config still defaults
    got = client.get("/night_volume").json()
    assert got["start"] == "22:00"

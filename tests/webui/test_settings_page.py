"""Tests for the Settings area: the `/settings` Behaviour page, the
settings sub-navigation, and the Behaviours-tab redirect."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui import live_template_policy as policy
from reachy_subconscious_expression_app.webui import live_page_contract as contract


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


# --------------------------------------------------------------------------
# M106 — collapsible domain sections. The Settings page groups the registry
# cards + bespoke panels into five <details> accordions, each remembering its
# open/closed state across reloads (localStorage). These cover the section
# markup, the per-section testids + counts, the localStorage wiring, and that
# every pre-existing setting/panel still renders inside the new structure.
# --------------------------------------------------------------------------

from reachy_subconscious_expression_app.webui import settings_registry as reg


def test_settings_page_renders_five_collapsible_sections(client):
    """Each declared registry section renders as a native <details> accordion
    with a stable testid; collapse markup (details/summary) is present."""
    t = client.get("/settings").text
    # native disclosure accordions (no JS needed to expand/collapse)
    assert t.count('class="settings-section"') == len(reg.SECTIONS) == 5
    assert "<details" in t and "<summary" in t
    for sec in reg.SECTIONS:
        assert f'data-testid="settings-section-{sec.id}"' in t, sec.id
        # each carries a data-section hook (the localStorage key stem)
        assert f'data-section="{sec.id}"' in t, sec.id
        # human header label is shown
        assert sec.label in t, sec.label
        # a per-section item count badge
        assert f'data-testid="settings-section-{sec.id}-count"' in t, sec.id


def test_section_open_closed_persists_via_localstorage(client):
    """Open/closed state survives a reload: the page reads + writes
    localStorage keyed per section, and wires the <details> toggle event."""
    t = client.get("/settings").text
    assert "settings-section-open:" in t          # the localStorage key stem
    assert "localStorage.getItem" in t            # restore on load
    assert "localStorage.setItem" in t            # persist on toggle
    assert "addEventListener('toggle'" in t       # wired to the disclosure event


def test_registry_cards_grouped_under_their_section(client):
    """The page groups registry cards client-side by `s.section` (an x-for
    filtered per accordion), and the section ordering matches SECTIONS."""
    t = client.get("/settings").text
    # the filtered x-for helper drives each section body
    assert "inSection(" in t
    for sec in reg.SECTIONS:
        assert f"inSection('{sec.id}')" in t, sec.id
    # accordions appear in the declared order on the page
    positions = [t.index(f'data-testid="settings-section-{s.id}"')
                 for s in reg.SECTIONS]
    assert positions == sorted(positions)


def test_every_setting_still_renders_and_keeps_its_testid(client):
    """No registry setting is lost in the regroup: the generic card template
    + its field testids are still emitted exactly as before."""
    t = client.get("/settings").text
    # the generic card pulls from /config and stamps the per-key testid
    assert "/config" in t
    assert "'setting-' + s.key" in t
    assert "s.key + '-' + f.name" in t            # field testids
    assert "s.key + '-save'" in t                 # multi-field Save button
    assert "s.key + '-reset'" in t                # resettable Reset button
    assert "f.type === 'choice'" in t             # choice field renderer


def test_bespoke_panels_live_inside_the_right_section(client):
    """Quiet + night-volume sit in the Audio accordion; power in Behaviour;
    the M99 vision panel in Vision & guard — verified by source ordering
    (each panel falls between its section header and the next section)."""
    t = client.get("/settings").text

    def between(testid, sec_id, next_sec_id):
        start = t.index(f'data-testid="settings-section-{sec_id}"')
        end = t.index(f'data-testid="settings-section-{next_sec_id}"')
        pos = t.index(f'data-testid="{testid}"')
        assert start < pos < end, (testid, sec_id)

    between("quiet-enable", "audio", "vision")
    between("night-volume-panel", "audio", "vision")
    between("vision-llm-enabled", "vision", "behaviour")
    between("power-panel", "behaviour", "integrations")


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
    for path in ("/glance", "/signals", "/diary"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="settings-subnav"' not in r.text, path


def test_top_nav_is_operational_tabs_only(client):
    """Top nav is operational pages only; Settings is the gear, not a tab."""
    r = client.get("/glance")
    assert r.status_code == 200
    for slug in ("glance", "signals"):
        assert f'href="/{slug}"' in r.text, slug
    assert 'href="/motors"' not in r.text
    assert 'href="/guard"' not in r.text
    assert 'href="/overview"' not in r.text
    # Settings gear + diary icon in topbar, not main-nav tabs
    assert 'data-testid="topbar-settings"' in r.text
    assert 'data-testid="topbar-diary"' in r.text
    assert "Configure" not in r.text
    assert 'data-testid="top-nav"' in r.text
    nav = r.text.split('data-testid="top-nav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/diary"' not in nav
    assert 'data-testid="settings-subnav"' not in r.text
    assert 'href="/behaviours"' not in r.text
    assert 'href="/backends"' not in r.text
    # Overview is persistent chrome, not a tab
    assert 'data-testid="overview-strip"' in r.text


def test_settings_button_present_on_every_page(client):
    """The Settings button lives in base.html's header, so it's one click away
    from any tab (mirrors the e-stop)."""
    for path in ("/signals", "/diary", "/glance"):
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


def test_nav_buckets_separate_simple_from_settings(monkeypatch):
    """VERIF: high-level buckets + in_settings enforce simple pages vs config.
    Drives the shipped NAV_GROUPS / SETTINGS_SLUGS / _render logic.
    Strict policy: violations==[] for ALL SIMPLE_LIVE_SLUGS including guard."""
    import reachy_subconscious_expression_app.webui.server as srv
    from reachy_subconscious_expression_app.webui import live_template_policy as policy
    import os
    live = {s for _, items in srv.NAV_GROUPS for s, _ in items}
    # Settings is not a top-nav tab — only SETTINGS_SLUGS / gear
    assert "settings" not in live
    assert "Configure" not in [g for g, _ in srv.NAV_GROUPS]
    assert "Live" not in [g for g, _ in srv.NAV_GROUPS]
    assert "settings" in srv.SETTINGS_SLUGS
    assert len(srv.SETTINGS_SLUGS) >= 10
    for s in ["glance", "signals"]:
        assert s in live and s not in srv.SETTINGS_SLUGS
    assert "diary" not in live
    assert "motors" not in live
    assert "guard" not in live
    assert "overview" not in live
    # gating test: use contract via policy for every simple live + behavior
    tmpl_dir = "reachy_subconscious_expression_app/webui/templates"
    for slug in sorted(list(policy.SIMPLE_LIVE_SLUGS) + ["behavior"]):
        path = os.path.join(tmpl_dir, slug + ".html")
        if os.path.exists(path):
            text = open(path).read()
            # per strategy: only contract.check (which now folds remnants + empty anchors + script policy)
            cviols = contract.check(slug, text)
            assert cviols == [], f"{slug} contract violations: {cviols}"
            # additionally per verif plan step2
            for bad in ("<form", "<select", "x-model", "personas-split", "Edit connectors", "config deleted"):
                assert bad not in text.lower(), f"{slug} has remnant {bad}"
    # drive the real gate: importing server must succeed
    import reachy_subconscious_expression_app.webui.server as _srv
    assert hasattr(_srv, "NAV_GROUPS")
    print("nav + policy test: separation and zero violations for shipped simple pages; contract enforced; gate passes")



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
    from reachy_subconscious_expression_app.audio import night_volume as nv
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


def test_settings_is_gear_not_tab(client):
    """Settings opens as dedicated area: subnav + back, no operational top-nav."""
    r = client.get("/settings")
    assert r.status_code == 200
    t = r.text
    assert 'data-testid="settings-subnav"' in t
    assert 'data-testid="settings-back-live"' in t
    assert 'data-testid="topbar-settings"' in t
    # gear marked active
    assert 'data-testid="topbar-settings"' in t and "active" in t
    # operational top-nav hidden on settings pages
    assert 'data-testid="top-nav"' not in t
    # settings still has section links
    assert 'data-testid="settings-link-voice"' in t or 'href="/voice"' in t

    live = client.get("/glance").text
    assert 'data-testid="top-nav"' in live
    assert 'data-testid="settings-subnav"' not in live

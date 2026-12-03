"""Tests for the Settings area: the `/settings` hub (core config + five
domain accordions), the settings sub-navigation, and the Behaviours-tab
redirect."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui import live_template_policy as policy
from reachy_subconscious_expression_app.webui import live_page_contract as contract
from reachy_subconscious_expression_app.webui import settings_registry as reg


@pytest.fixture
def client():
    return TestClient(server.app)


def test_settings_page_renders_behaviour_section(client):
    """`/settings` hub still hosts registry-driven cards + quiet-mode panel
    (Behaviour is one accordion among five, not the whole page)."""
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


def test_settings_hub_title_is_core_not_behaviour_scope(client):
    """IA hierarchy: `/settings` is the Core hub, not a Behaviour-only page.

    H2 must frame the hub (Settings / Core); Behaviour remains one of five
    peer accordion section labels. The active settings-subnav link must not
    be labeled solely 'Behaviour'.
    """
    r = client.get("/settings")
    assert r.status_code == 200
    t = r.text

    h2_match = re.search(r"<h2[^>]*>(.*?)</h2>", t, re.I | re.S)
    assert h2_match, "settings page must have an H2 hub title"
    h2 = re.sub(r"\s+", " ", h2_match.group(1)).strip()
    h2_lower = h2.lower()

    # Hub title: Settings / Core framing, not Behaviour-as-page-scope
    assert "settings" in h2_lower, h2
    assert h2_lower not in ("behaviour", "behavior"), h2
    assert not re.fullmatch(r"settings\s*[—\-–:]\s*behaviou?r", h2_lower), (
        f"H2 must not scope the whole page as Behaviour only: {h2!r}"
    )
    assert "core" in h2_lower, f"H2 should name Core hub: {h2!r}"

    # All five SECTIONS accordion labels still present
    for sec in reg.SECTIONS:
        assert sec.label in t, sec.label

    # Active subnav link for slug settings is not labeled solely 'Behaviour'
    link_m = re.search(
        r'data-testid="settings-link-settings"[^>]*>(.*?)</a>',
        t,
        re.I | re.S,
    )
    assert link_m, "settings-subnav must include settings-link-settings"
    link_label = re.sub(r"\s+", " ", link_m.group(1)).strip()
    assert link_label.lower() not in ("behaviour", "behavior"), link_label
    assert "core" in link_label.lower(), link_label

    # Same string must not be both sole H2 scope word and a peer accordion label.
    # Extract H2 scope tail after Settings — / Settings - etc.; if that tail
    # equals a SECTIONS label, the hub is mis-scoped as that section alone.
    scope_m = re.match(r"settings\s*[—\-–:]\s*(.+)$", h2_lower)
    if scope_m:
        scope_tail = scope_m.group(1).strip()
        peer_labels = {s.label.lower() for s in reg.SECTIONS}
        assert scope_tail not in peer_labels, (
            f"H2 scope {scope_tail!r} collides with a peer accordion label"
        )


def test_quiet_mode_help_honest_about_tts_gate(client):
    """Quiet help must not promise unconditional spoken delivery for critical.

    Critical urgency still drains / bypasses quiet batching, but spoken
    output requires Announcement TTS (master gate, default OFF). Copy that
    says critical ALWAYS speaks (or ALWAYS bypasses without a TTS caveat)
    misleads operators when the gate is off.
    """
    r = client.get("/settings")
    assert r.status_code == 200
    text = r.text
    # Anchor on the quiet panel controls, then take the preceding <h3>Quiet
    # mode</h3> help block (page intro also says "quiet" in other places).
    enable_pos = text.index('data-testid="quiet-enable"')
    quiet_h = text.rfind("<h3>Quiet mode</h3>", 0, enable_pos)
    assert quiet_h != -1
    help_start = text.index("<p", quiet_h)
    help_end = text.index("</p>", help_start)
    help_html = text[help_start:help_end]
    help_l = help_html.lower()

    # Still documents critical drain / quiet-batch bypass.
    assert "critical" in help_l
    assert (
        "bypass" in help_l
        or "drain" in help_l
        or "batch" in help_l
    ), help_html

    # Must not claim unconditional spoken delivery.
    assert "always bypasses" not in help_l
    assert "always speaks" not in help_l
    assert "always spoken" not in help_l
    # Absolute "ALWAYS" next to critical is the old dishonest contract.
    if "always" in help_l:
        always_idx = help_l.index("always")
        window = help_l[max(0, always_idx - 40): always_idx + 40]
        assert "critical" not in window, window

    # Must mention that spoken output depends on Announcement TTS (or equiv).
    assert (
        "announcement tts" in help_l
        or "tts" in help_l
        or "spoken only when" in help_l
    ), help_html


# --------------------------------------------------------------------------
# M106 — collapsible domain sections. The Settings page groups the registry
# cards + bespoke panels into five <details> accordions, each remembering its
# open/closed state across reloads (localStorage). These cover the section
# markup, the per-section testids + counts, the localStorage wiring, and that
# every pre-existing setting/panel still renders inside the new structure.
# --------------------------------------------------------------------------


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
    """Settings sections (incl. Signals) render sub-nav; home/diary do not."""
    for path in ("/voice", "/signals", "/settings"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="settings-subnav"' in r.text, path
    for path in ("/glance", "/diary"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="settings-subnav"' not in r.text, path


def test_tabless_shell_home_is_operating_mode(client):
    """No operational top-nav tabs; home is /glance with topbar chrome only."""
    r = client.get("/glance")
    assert r.status_code == 200
    assert 'data-testid="top-nav"' not in r.text
    assert 'href="/motors"' not in r.text
    assert 'href="/guard"' not in r.text
    assert 'href="/overview"' not in r.text
    assert 'data-testid="topbar-home"' in r.text
    assert 'href="/glance"' in r.text
    assert 'data-testid="topbar-settings"' in r.text
    assert 'data-testid="topbar-diary"' in r.text
    assert "Configure" not in r.text
    assert 'data-testid="settings-subnav"' not in r.text
    assert 'data-testid="overview-strip"' in r.text
    assert 'data-testid="operating-mode-page"' in r.text
    # Signals lives under Settings, not a home tab
    assert 'data-testid="settings-link-signals"' not in r.text


def test_signals_is_settings_section(client):
    """Signals moved into Settings sub-nav (core group)."""
    r = client.get("/signals")
    assert r.status_code == 200
    assert 'data-testid="settings-subnav"' in r.text
    assert 'data-testid="settings-link-signals"' in r.text
    assert 'data-testid="signals-page"' in r.text


def test_settings_button_present_on_every_page(client):
    """Settings + home robot icons live in base.html's header on every page."""
    for path in ("/signals", "/diary", "/glance"):
        r = client.get(path)
        assert r.status_code == 200
        assert 'data-testid="topbar-settings"' in r.text
        assert 'href="/settings"' in r.text
        assert 'data-testid="topbar-home"' in r.text
        assert 'href="/glance"' in r.text


def test_behaviours_redirects_to_settings(client):
    """The Behaviours tab folded into Settings; the old URL redirects so
    bookmarks keep working."""
    r = client.get("/behaviours", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/settings"
    # and following it lands on the Settings core hub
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
    """Tabless home: SIMPLE_LIVE is glance only; Signals is SETTINGS_SLUGS."""
    import reachy_subconscious_expression_app.webui.server as srv
    from reachy_subconscious_expression_app.webui import live_template_policy as policy
    import os
    live_nav = {s for _, items in srv.NAV_GROUPS for s, _ in items}
    assert live_nav == set()  # no operational top-nav tabs
    assert srv.SIMPLE_LIVE_SLUGS == {srv.HOME_SLUG} == {"glance"}
    assert "settings" in srv.SETTINGS_SLUGS
    assert "signals" in srv.SETTINGS_SLUGS
    assert len(srv.SETTINGS_SLUGS) >= 10
    assert "diary" not in live_nav
    assert "motors" not in live_nav
    assert "guard" not in live_nav
    assert "overview" not in live_nav
    tmpl_dir = "reachy_subconscious_expression_app/webui/templates"
    for slug in sorted(list(policy.SIMPLE_LIVE_SLUGS) + ["behavior"]):
        path = os.path.join(tmpl_dir, slug + ".html")
        if os.path.exists(path):
            text = open(path).read()
            cviols = contract.check(slug, text)
            assert cviols == [], f"{slug} contract violations: {cviols}"
            for bad in ("<form", "<select", "x-model", "personas-split", "Edit connectors", "config deleted"):
                assert bad not in text.lower(), f"{slug} has remnant {bad}"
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
    assert "Sleep (quiet)" in r.text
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


def test_night_volume_badge_dimmed_only_when_applied_phase_night(client, nv_isolated):
    """Honesty: badge must not claim 'dimmed' from clock phase alone.

    Clock phase can be night while the scheduler has not yet applied the dim
    (applied_phase is None). The panel must load applied_phase from
    GET /night_volume and bind dimmed wording only when applied_phase==='night';
    night + not applied → pending (or not applied); day → Day.
    """
    from reachy_subconscious_expression_app.audio import night_volume as nv
    from datetime import datetime

    # Fresh state: no applied transition persisted.
    nv.set_config(enabled=True, start="22:00", end="07:00", volume_pct=20)
    assert nv._read_state_file().get("applied_phase") is None

    # Force a night clock phase without any applied_phase.
    night_status = nv.status(datetime(2024, 1, 15, 23, 30))
    assert night_status["phase"] == "night"
    assert night_status["applied_phase"] is None

    # GET /night_volume must expose both fields (panel payload contract).
    # Under real wall clock phase may be day or night; applied_phase stays None
    # until the scheduler ticks. Pin via status() shape + live GET fields.
    got = client.get("/night_volume").json()
    assert "phase" in got and "applied_phase" in got
    assert got["applied_phase"] is None

    t = client.get("/settings").text
    # Panel JS must load and hold applied_phase (not only phase).
    assert "applied_phase" in t
    assert "this.applied_phase" in t
    assert "b.applied_phase" in t

    # Badge must not map clock phase alone to 'NIGHT — dimmed'.
    # Broken contract: ternary on phase only, e.g.
    #   x-text="phase === 'night' ? 'NIGHT — dimmed' : ..."
    # Use a regex so applied_phase === 'night' is not a false positive.
    import re
    broken = re.search(
        r"(?<![\w.])phase\s*===\s*['\"]night['\"]\s*\?\s*['\"]NIGHT — dimmed['\"]",
        t,
    )
    assert broken is None, (
        "badge still claims dimmed from clock phase alone; bind to applied_phase"
    )
    # Dimmed only when the applied phase is night.
    assert re.search(r"applied_phase\s*===\s*['\"]night['\"]", t)
    assert "NIGHT — dimmed" in t
    # Pending / not-applied wording when clock is night but dim not applied.
    assert "NIGHT — pending" in t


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
    assert 'href="/voice"' in t

    live = client.get("/glance").text
    assert 'data-testid="top-nav"' not in live  # tabless home
    assert 'data-testid="settings-subnav"' not in live
    assert 'data-testid="operating-mode-page"' in live


# --------------------------------------------------------------------------
# Mobile a11y — number/time/select touch targets on /settings
# iOS zooms inputs with font-size <16px; 44px min height is the touch target
# floor. Controls must share .setting-control (not fragile padding:3px 6px
# with sub-16px fonts) and CSS must guarantee sizes at least under
# @media (max-width: 600px).
# --------------------------------------------------------------------------


def _css_rule_block(css: str, selector: str) -> str:
    """Return the first `{...}` block body after `selector` (brace-balanced)."""
    i = css.find(selector)
    assert i >= 0, f"selector not found: {selector!r}"
    brace = css.find("{", i)
    assert brace >= 0, f"no opening brace after {selector!r}"
    depth = 0
    for j in range(brace, len(css)):
        if css[j] == "{":
            depth += 1
        elif css[j] == "}":
            depth -= 1
            if depth == 0:
                return css[brace + 1:j]
    raise AssertionError(f"unbalanced braces for {selector!r}")


def _px(decl_value: str) -> float:
    """Parse a CSS length like '16px' into a float; reject non-px for tests."""
    v = decl_value.strip().rstrip(";")
    assert v.endswith("px"), f"expected px unit, got {v!r}"
    return float(v[:-2])


def test_settings_number_time_select_touch_friendly(client):
    """Settings number/time/select: shared .setting-control, ≥16px text,
    ≥44px min-height (at least in the mobile media query)."""
    from pathlib import Path
    import re

    r = client.get("/settings")
    assert r.status_code == 200
    t = r.text

    # Anchor controls the work item names
    assert 'data-testid="quiet-minutes"' in t
    for tid in ("night-volume-start", "night-volume-end", "night-volume-pct"):
        assert f'data-testid="{tid}"' in t, tid

    # Shared class on the quiet minutes number + night volume time/number
    # and on the generic registry number/choice renderers.
    for needle in (
        'data-testid="quiet-minutes"',
        'data-testid="night-volume-start"',
        'data-testid="night-volume-end"',
        'data-testid="night-volume-pct"',
        'type="number"',
        "f.type === 'choice'",
    ):
        assert needle in t

    # Each named control must carry setting-control on its input/select tag.
    for tid in ("quiet-minutes", "night-volume-start",
                "night-volume-end", "night-volume-pct"):
        tag_m = re.search(
            rf'<(?:input|select)\b[^>]*data-testid="{re.escape(tid)}"[^>]*/?>',
            t,
        )
        assert tag_m, f"control tag for {tid} not found"
        tag = tag_m.group(0)
        assert "setting-control" in tag, (
            f"{tid} must use class setting-control; got {tag}"
        )

    # Registry-driven number + select must use the shared class (template source)
    assert 'class="setting-control"' in t
    # number field in the generic renderer
    assert re.search(
        r'type="number"[^>]*setting-control|setting-control[^>]*type="number"',
        t,
    )
    # choice/select in the generic renderer
    assert re.search(
        r'<select[^>]*setting-control|setting-control[^>]*>[\s\S]*?</select>'
        r'|<select[^>]*class="[^"]*setting-control',
        t,
    )

    # Must not ship the fragile compact inline size on these controls
    # (padding:3px 6px alone with no shared class was the a11y bug).
    fragile = re.findall(
        r'<(?:input|select)\b[^>]*padding:\s*3px\s+6px[^>]*>',
        t,
    )
    assert not fragile, (
        "settings number/time/select must not use padding:3px 6px inline; "
        f"found {len(fragile)}: {fragile[:2]!r}"
    )

    css_path = Path(server.__file__).resolve().parent / "static" / "style.css"
    css = css_path.read_text()
    assert ".setting-control" in css

    # Prefer mobile media rules; fall back to base .setting-control if it
    # already meets the floor (always-on touch sizing is fine).
    mobile = re.search(
        r"@media\s*\(\s*max-width:\s*600px\s*\)\s*\{",
        css,
    )
    assert mobile, "expected @media (max-width: 600px) in style.css"
    # Slice from media open to a reasonable window; find .setting-control inside
    media_start = mobile.start()
    # brace-balance the media block
    brace = css.find("{", media_start)
    depth = 0
    media_end = len(css)
    for j in range(brace, len(css)):
        if css[j] == "{":
            depth += 1
        elif css[j] == "}":
            depth -= 1
            if depth == 0:
                media_end = j
                break
    media_body = css[brace + 1:media_end]

    def _props_for(block: str) -> dict[str, str]:
        props = {}
        for part in block.split(";"):
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            props[k.strip()] = v.strip()
        return props

    base_block = _css_rule_block(css, ".setting-control")
    base_props = _props_for(base_block)

    mobile_props: dict[str, str] = {}
    if ".setting-control" in media_body:
        # extract first .setting-control rule inside media
        mi = media_body.find(".setting-control")
        mb = media_body.find("{", mi)
        depth = 0
        for j in range(mb, len(media_body)):
            if media_body[j] == "{":
                depth += 1
            elif media_body[j] == "}":
                depth -= 1
                if depth == 0:
                    mobile_props = _props_for(media_body[mb + 1:j])
                    break

    # Effective mobile = base overridden by media
    effective = {**base_props, **mobile_props}
    assert "font-size" in effective, (
        ".setting-control must set font-size (base or mobile media)"
    )
    assert "min-height" in effective, (
        ".setting-control must set min-height (base or mobile media)"
    )
    assert _px(effective["font-size"]) >= 16.0, effective["font-size"]
    assert _px(effective["min-height"]) >= 44.0, effective["min-height"]
    # padding floor: at least 8px vertical / 12px horizontal when declared
    if "padding" in effective:
        pad = effective["padding"]
        # accept "8px 12px" or similar
        nums = [float(x) for x in re.findall(r"([\d.]+)px", pad)]
        assert nums, f"padding should use px: {pad!r}"
        if len(nums) == 1:
            assert nums[0] >= 8.0, pad
        else:
            assert nums[0] >= 8.0 and nums[1] >= 12.0, pad


# #413 — every SECTIONS id renders a data-section node.
def test_every_section_id_renders(client):
    from reachy_subconscious_expression_app.webui import settings_registry as reg
    html = client.get("/settings").text
    for sec in reg.SECTIONS:
        assert f'data-section="{sec.id}"' in html, sec.id

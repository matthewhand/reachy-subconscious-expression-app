"""Measure the real header and settings controls with hardware isolated."""

from pathlib import Path
from urllib.parse import urlsplit

import json

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.webui import server  # noqa: E402
from tests.webui.test_workspace_ui_68 import SHOTS, VIEWPORTS, browser  # noqa: E402,F401

ORIGIN = "http://127.0.0.1:18767"
PAGES = ("/settings", "/mcp_bridges", "/personas")
HEADER_CONTROLS = 'header.hud-bar :is(button, a[href], summary, input[type="range"])'
FORM_CONTROLS = 'main :is(button, summary, input:not([type="hidden"]), select, textarea)'


@pytest.fixture
def settings_browser(browser, monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "off")
    client = TestClient(server.app)
    contexts = []

    def open_page(path, width=390, height=844, theme="dark", pending=0):
        context = browser.new_context(viewport={"width": width, "height": height},
                                      color_scheme=theme, has_touch=width <= 700)
        contexts.append(context)
        page = context.new_page()
        errors, writes = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        def intercept(route):
            req = route.request
            u = urlsplit(req.url)
            if f"{u.scheme}://{u.netloc}" != ORIGIN:
                errors.append(f"External request: {u.netloc}{u.path}")
                route.abort()
            elif req.method != "GET":
                writes.append((req.method, u.path))
                route.fulfill(json={"ok": True})
            elif u.path == "/state":
                route.fulfill(json={"guardian": {"state": "IDLE", "motor_estop": False}})
            elif u.path == "/audio/volume":
                route.fulfill(json={"volume_pct": 35})
            elif u.path == "/diary/summary":
                route.fulfill(json={"rows": []})
            elif u.path == "/diary/data":
                route.fulfill(json={"entries": [], "count": 0})
            elif u.path.startswith("/camera/"):
                route.fulfill(json={"ok": False, "enabled": False})
            elif u.path in PAGES or u.path.startswith("/static/"):
                response = client.get(u.path + (f"?{u.query}" if u.query else ""))
                route.fulfill(status=response.status_code, headers=dict(response.headers),
                              body=response.content)
            else:
                route.fulfill(json={})

        context.route("**/*", intercept)
        context.route_web_socket("**/*", lambda ws: ws.send(json.dumps({
            "guardian": {"state": "IDLE"},
            "queue": {"pending": pending, "urgent_pending": 0},
        })))
        page.goto(ORIGIN + path, wait_until="networkidle")
        assert not writes
        return page, errors, writes

    yield open_page
    for context in contexts:
        context.close()


def _undersized(page, selector):
    return page.locator(f"{selector}:visible").evaluate_all("""nodes => nodes.flatMap(node => {
        const {width, height} = node.getBoundingClientRect();
        return width >= 44 && height >= 44 ? [] :
            [[node.dataset.testid || node.name || node.textContent.trim().slice(0, 30), width, height]];
    })""")


@pytest.mark.parametrize("name,width,height,_layout", [
    ("phone320", 320, 537, "phone"), *VIEWPORTS, ("light", 390, 844, "phone"),
])
def test_header_targets(settings_browser, name, width, height, _layout):
    page, errors, _ = settings_browser("/settings", width, height, "light" if name == "light" else "dark")
    assert page.locator(f"{HEADER_CONTROLS}:visible").count() >= 5
    assert not _undersized(page, HEADER_CONTROLS)
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    estop = page.get_by_test_id("topbar-terminate-motors").bounding_box()
    assert estop and estop["x"] >= 0 and estop["x"] + estop["width"] <= width
    assert estop["y"] >= 0 and estop["y"] + estop["height"] <= height
    assert not errors
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=f"{SHOTS}/settings-{name}.png", animations="disabled",
                        mask=[page.get_by_test_id("topbar-thumb-img")])


@pytest.mark.parametrize("path,selector", [
    ("/settings", 'input[type="radio"]'),
    ("/mcp_bridges", '[data-testid^="bridge-toggle-"]'),
    ("/personas", '[data-testid="persona-attitude-toggle"]'),
])
def test_settings_form_targets(settings_browser, path, selector):
    page, errors, _ = settings_browser(path)
    page.locator("main details").evaluate_all("items => items.forEach(item => { item.open = true; })")
    assert page.locator(f"{selector}:visible").count() > 0
    assert not _undersized(page, FORM_CONTROLS)
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    assert not errors


def test_mcp_checkbox_edge_is_tappable(settings_browser):
    page, errors, writes = settings_browser("/mcp_bridges")
    toggle = page.get_by_test_id("bridge-toggle-slack")
    assert toggle.count() == 1, "The fixture should render the preloaded Slack bridge"
    with page.expect_response(lambda r: r.url.endswith("/mcp_bridges/toggle")):
        toggle.tap(position={"x": 3, "y": 3})
    assert writes == [("POST", "/mcp_bridges/toggle")]
    assert not errors


def test_header_targets_before_density_initializes(settings_browser):
    page, errors, _ = settings_browser("/settings")
    page.evaluate("document.documentElement.removeAttribute('data-ui-density')")
    assert page.locator(f"{HEADER_CONTROLS}:visible").count() >= 5
    assert not _undersized(page, HEADER_CONTROLS)
    assert not errors

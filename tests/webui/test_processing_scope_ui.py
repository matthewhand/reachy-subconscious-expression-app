"""processing_scope Settings control at the standard viewports.

Headless pass is not a sign-off. No camera, no LAN / tokens / home paths.
"""

from __future__ import annotations

import os
import socket
import threading
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.webui import server  # noqa: E402

VIEWPORTS = [
    ("s10e", 320, 537),
    ("phone360", 360, 800),
    ("phone390", 390, 844),
    ("tablet_portrait", 768, 1024),
    ("tablet_landscape", 1024, 768),
    ("laptop", 1280, 720),
    ("desktop", 1920, 1080),
]
SHOTS = os.environ.get("REACHY_UI_SHOTS")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def base_url(monkeypatch, tmp_path):
    from uvicorn import Config, Server

    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    from reachy_subconscious_expression_app.core import user_settings as us
    us._cache["key"] = None
    us._cache["data"] = {}

    port = _free_port()
    srv = Server(Config(app=server.app, host="127.0.0.1", port=port,
                        log_level="warning", loop="asyncio"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            import time
            time.sleep(0.1)
    else:
        raise RuntimeError("server did not start")
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(timeout=3)


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no chromium: {e}")
        yield b
        b.close()


class Page:
    def __init__(self, browser, base, w, h, theme="dark"):
        self.ctx = browser.new_context(viewport={"width": w, "height": h})
        self.errors: list[str] = []

        def _route(route):
            if route.request.method.upper() not in ("GET", "HEAD", "OPTIONS"):
                route.fulfill(status=200, content_type="application/json",
                              body='{"ok":true}')
                return
            route.continue_()

        self.ctx.route("**/*", _route)
        self.pg = self.ctx.new_page()
        self.pg.on("console", lambda m: self.errors.append(m.text)
                   if m.type == "error" else None)
        self.pg.on("pageerror", lambda e: self.errors.append(str(e)))
        self.base, self.theme = base, theme

    def open(self):
        self.pg.goto(f"{self.base}/settings?theme={self.theme}",
                     wait_until="domcontentloaded")
        self.pg.wait_for_selector('[data-testid="topbar-processing-scope"]',
                                  timeout=8000)
        return self

    def close(self):
        self.ctx.close()


@pytest.fixture
def mk(browser, base_url):
    made = []

    def _mk(w, h, theme="dark"):
        p = Page(browser, base_url, w, h, theme)
        made.append(p)
        return p

    yield _mk
    for p in made:
        p.close()


def _no_overflow(p):
    return p.pg.evaluate(
        "document.documentElement.scrollWidth <= innerWidth + 1 "
        "&& document.body.scrollWidth <= innerWidth + 1"
    )


@pytest.mark.parametrize("name,w,h", VIEWPORTS)
def test_processing_scope_settings_layout(mk, name, w, h):
    p = mk(w, h).open()
    p.pg.wait_for_timeout(400)
    assert p.errors == []
    assert _no_overflow(p), f"horizontal overflow at {w}x{h}"
    assert p.pg.locator(".btn-estop, .estop, [data-testid='topbar-estop-latch']").count() >= 1
    chip = p.pg.locator('[data-testid="topbar-processing-scope"]')
    assert chip.count() >= 1
    details = p.pg.locator('[data-testid="settings-section-audio"]')
    if details.count() and not details.first.evaluate("el => el.open"):
        details.first.click()
    p.pg.wait_for_selector('[data-testid="processing_scope-device"]', timeout=8000)
    group = p.pg.locator('fieldset[data-testid="processing_scope-radios"]')
    assert group.count()
    assert group.first.evaluate("el => el.tagName") == "FIELDSET"
    assert group.locator("legend").count() >= 1
    device = p.pg.locator('[data-testid="processing_scope-device"]')
    lan = p.pg.locator('[data-testid="processing_scope-lan"]')
    cloud = p.pg.locator('[data-testid="processing_scope-cloud"]')
    assert device.get_attribute("type") == "radio"
    assert lan.get_attribute("type") == "radio"
    assert cloud.get_attribute("type") == "radio"
    name = device.get_attribute("name")
    assert name and lan.get_attribute("name") == name and cloud.get_attribute("name") == name
    assert lan.is_checked()
    assert not device.is_checked()
    assert not cloud.is_checked()
    body = group.inner_text()
    assert "On-device" in body and "LAN" in body and "Cloud" in body
    assert "this robot only" in body.lower()
    assert "home-lan" in body.lower() or "home LAN" in body.lower()
    row = device.locator("xpath=ancestor::label[1]")
    box = row.bounding_box()
    if box and w <= 390:
        assert box["height"] >= 44
    card = p.pg.locator('[data-testid="setting-processing_scope"]')
    if card.count():
        card.first.scroll_into_view_if_needed()
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        p.pg.screenshot(path=str(Path(SHOTS) / f"scope_{name}.png"),
                        full_page=False)


def test_processing_scope_light_theme(mk):
    p = mk(1280, 720, theme="light").open()
    p.pg.wait_for_timeout(300)
    assert p.errors == []
    assert _no_overflow(p)
    details = p.pg.locator('[data-testid="settings-section-audio"]')
    if details.count() and not details.first.evaluate("el => el.open"):
        details.first.click()
    card = p.pg.locator('[data-testid="setting-processing_scope"]')
    if card.count():
        card.first.scroll_into_view_if_needed()
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        p.pg.screenshot(path=str(Path(SHOTS) / "scope_light.png"),
                        full_page=False)

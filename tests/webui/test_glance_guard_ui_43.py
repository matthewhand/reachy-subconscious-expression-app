"""Issue #43 — Guard blacklist chip on /glance (headless shots, not a sign-off)."""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.webui import server  # noqa: E402

SHOTS = os.environ.get("REACHY_UI_SHOTS")
VIEWPORTS = (
    (360, 800),
    (390, 844),
    (768, 1024),
    (1280, 720),
    (1920, 1080),
)
_LIGHT_CSS = """
html{--bg:#f4f5f8;--bg2:#fff;--bg3:#eceef4;--border:#c9ced8;--muted:#5c6374;
--fg:#1a1d26;--ember:#c67a2e;--info:#1d4f91;--ok:#2f7a38;--warn:#8a6a00;--bad:#9a2424}
html,body{background:#f4f5f8;color:#1a1d26}
"""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def glance_url():
    from uvicorn import Config, Server

    port = _free_port()
    srv = Server(Config(
        app=server.app, host="127.0.0.1", port=port,
        log_level="warning", loop="asyncio",
    ))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        srv.should_exit = True
        raise RuntimeError("webui did not start")
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(timeout=3)


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover
            pytest.skip(f"chromium unavailable: {exc}")
        yield b
        b.close()


def _open(browser, glance_url, w, h):
    ctx = browser.new_context(viewport={"width": w, "height": h})

    def route(r):
        req = r.request
        if req.method != "GET":
            r.fulfill(status=200, content_type="application/json",
                      body='{"ok":true}')
        else:
            r.continue_()

    ctx.route("**/*", route)
    pg = ctx.new_page()
    errors = []
    pg.on("console", lambda m: errors.append(m.text)
          if m.type == "error" and "404" not in m.text else None)
    pg.goto(f"{glance_url}/glance?mode=guard", wait_until="domcontentloaded")
    pg.wait_for_selector('[data-testid=guard-label-blacklist]',
                         state="attached", timeout=4000)
    return ctx, pg, errors


@pytest.mark.parametrize("w,h", VIEWPORTS)
def test_glance_guard_blacklist_chip(browser, glance_url, w, h):
    ctx, pg, errors = _open(browser, glance_url, w, h)
    try:
        chip = pg.locator('[data-testid=guard-label-blacklist]')
        pg.wait_for_function(
            """() => {
              const e = document.querySelector('[data-testid=guard-label-blacklist]');
              return e && /suppressed:.*\\bcat\\b/.test((e.textContent||'').toLowerCase());
            }""",
            timeout=4000)
        assert "suppressed:" in chip.inner_text().lower()
        assert "cat" in chip.inner_text().lower()
        overflow = pg.evaluate(
            "() => document.documentElement.scrollWidth <= innerWidth + 1 "
            "&& document.body.scrollWidth <= innerWidth + 1"
        )
        assert overflow is True, "horizontal overflow"
        assert pg.locator(".btn-estop").count() >= 1
        assert errors == []
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.evaluate(
                "() => { const e=document.querySelector('[data-testid=guard-label-blacklist]');"
                " if (e) e.scrollIntoView({block:'center'}); }"
            )
            pg.screenshot(path=str(Path(SHOTS) / f"glance_guard_43b_{w}x{h}.png"))
    finally:
        ctx.close()


def test_one_light_glance_guard_shot(browser, glance_url):
    ctx, pg, errors = _open(browser, glance_url, 1280, 720)
    try:
        pg.add_style_tag(content=_LIGHT_CSS)
        pg.evaluate(
            """() => { document.documentElement.style.setProperty('--bg','#f4f5f8');
              document.body.style.background='#f4f5f8';
              document.body.style.color='#1a1d26'; }"""
        )
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.evaluate(
                "() => { const e=document.querySelector('[data-testid=guard-label-blacklist]');"
                " if (e) e.scrollIntoView({block:'center'}); }"
            )
            pg.screenshot(
                path=str(Path(SHOTS) / "glance_guard_43b_light_1280x720.png"))
        assert errors == []
    finally:
        ctx.close()

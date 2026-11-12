"""Issue #38 — Lab Copilot Apply honesty in a real browser.

Headless shots are not a sign-off. Need a real-phone pass.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

import reachy_subconscious_expression_app.webui.server as server  # noqa: E402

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
html,body{background:var(--bg);color:var(--fg)}
"""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def lab_url():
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


def _open(browser, lab_url, w, h):
    ctx = browser.new_context(viewport={"width": w, "height": h})
    writes: list[tuple[str, str]] = []

    def route(r):
        req = r.request
        if req.method != "GET":
            writes.append((req.method, req.url.split("?")[0]))
            r.fulfill(status=200, content_type="application/json",
                      body='{"ok":true}')
        else:
            r.continue_()

    ctx.route("**/*", route)
    pg = ctx.new_page()
    errors = []
    pg.on("console", lambda m: errors.append(m.text)
          if m.type == "error" else None)
    pg.goto(f"{lab_url}/lab/copilot", wait_until="domcontentloaded")
    pg.wait_for_selector('[data-testid=lab-copilot-input]')
    return ctx, pg, errors, writes


def _draft_and_apply(pg, phrase: str):
    pg.fill('[data-testid=lab-copilot-input]', phrase)
    pg.click('[data-testid=lab-copilot-send]')
    pg.wait_for_selector('[data-testid^=lab-copilot-apply-]', timeout=4000)
    pg.click('[data-testid^=lab-copilot-apply-]')


def test_unwired_apply_does_not_say_applied(browser, lab_url):
    ctx, pg, errors, writes = _open(browser, lab_url, 1280, 720)
    try:
        _draft_and_apply(pg, "guard my desk")
        pg.wait_for_selector(".cop-fail", timeout=3000)
        body = pg.inner_text(".cop-fail")
        assert "Not wired yet — no endpoint for guard_window" in body
        assert "✓ Applied" not in pg.inner_text("#copLog")
        assert writes == []
        assert errors == []
    finally:
        ctx.close()


def test_wired_apply_marks_applied(browser, lab_url):
    ctx, pg, errors, writes = _open(browser, lab_url, 1280, 720)
    try:
        _draft_and_apply(pg, "mute announcements")
        pg.wait_for_selector(".cop-done .okc", timeout=4000)
        assert "✓ Applied" in pg.inner_text("#copLog")
        assert "Not wired yet" not in pg.inner_text("#copLog")
        assert writes, "wired Apply must POST/PUT a live endpoint"
        assert errors == []
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.evaluate(
                "() => { scrollTo(0,0); const l=document.getElementById('copLog');"
                " if (l) l.scrollTop = l.scrollHeight; }"
            )
            pg.screenshot(
                path=str(Path(SHOTS) / "lab_copilot_38_wired_applied_1280x720.png")
            )
    finally:
        ctx.close()


@pytest.mark.parametrize("w,h", VIEWPORTS)
def test_copilot_viewports_no_overflow(browser, lab_url, w, h):
    ctx, pg, errors, writes = _open(browser, lab_url, w, h)
    try:
        _draft_and_apply(pg, "guard my desk")
        pg.wait_for_selector(".cop-fail", timeout=3000)
        overflow = pg.evaluate(
            "() => document.documentElement.scrollWidth <= innerWidth + 1 "
            "&& document.body.scrollWidth <= innerWidth + 1"
        )
        assert overflow is True, "horizontal overflow"
        estop = pg.locator(".estop")
        assert estop.count() >= 1
        box = estop.bounding_box()
        assert box and box["x"] + box["width"] <= w + 1, "E-STOP clipped"
        if w <= 390:
            taps = pg.evaluate(
                """() => [...document.querySelectorAll(
                  '.estop,[data-testid=lab-copilot-send],[data-testid^=lab-copilot-apply-]'
                )].map(e => { const r = e.getBoundingClientRect();
                  return [Math.round(r.width), Math.round(r.height)]; })"""
            )
            assert taps and all(a >= 44 and b >= 44 for a, b in taps), taps
        assert writes == []
        assert errors == []
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.evaluate(
                "() => { scrollTo(0,0); const l=document.getElementById('copLog');"
                " if (l) l.scrollTop = l.scrollHeight; }"
            )
            pg.screenshot(path=str(Path(SHOTS) / f"lab_copilot_38_{w}x{h}.png"))
    finally:
        ctx.close()


def test_one_light_copilot_shot(browser, lab_url):
    ctx, pg, errors, _writes = _open(browser, lab_url, 1280, 720)
    try:
        pg.add_style_tag(content=_LIGHT_CSS)
        pg.evaluate(
            """() => { const r = document.documentElement;
              r.style.setProperty('--bg','#f4f5f8');
              r.style.setProperty('--bg2','#fff');
              r.style.setProperty('--bg3','#eceef4');
              r.style.setProperty('--border','#c9ced8');
              r.style.setProperty('--muted','#5c6374');
              r.style.setProperty('--fg','#1a1d26');
              document.body.style.background = '#f4f5f8';
              document.body.style.color = '#1a1d26'; }"""
        )
        _draft_and_apply(pg, "guard my desk")
        pg.wait_for_selector(".cop-fail", timeout=3000)
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            pg.evaluate(
                "() => { scrollTo(0,0); const l=document.getElementById('copLog');"
                " if (l) l.scrollTop = l.scrollHeight; }"
            )
            pg.screenshot(path=str(Path(SHOTS) / "lab_copilot_38_light_1280x720.png"))
        assert errors == []
    finally:
        ctx.close()

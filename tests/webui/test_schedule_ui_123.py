"""Issue #123 — Schedule quiet-hours UI at the standard viewports.

Synthetic night-volume only. No camera, no home images, no LAN / tokens /
home paths. A headless pass is not a sign-off.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.audio import night_volume as nv  # noqa: E402
from reachy_subconscious_expression_app.webui import server  # noqa: E402

VIEWPORTS = [
    ("s10e", 320, 537),
    ("phone360", 360, 800),
    ("phone390", 390, 844),
    ("tablet_portrait", 768, 1024),
    ("tablet_landscape", 1024, 768),
    ("laptop", 1280, 720),
    ("desktop", 1920, 1080),
    ("ultrawide", 2560, 1080),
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

    nv_path = tmp_path / "night-volume.json"
    monkeypatch.setattr(nv, "STATE_FILE", nv_path)
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=14)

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
        self.posts: list[tuple[str, str, str]] = []

        def route(r):
            req = r.request
            path = req.url.split("?")[0]
            if req.method != "GET":
                body = req.post_data or ""
                self.posts.append((req.method, path, body))
                if "/night_volume" in path:
                    r.continue_()
                    return
                r.fulfill(status=200, content_type="application/json",
                          body='{"ok":true}')
                return
            r.continue_()

        self.ctx.route("**/*", route)
        self.pg = self.ctx.new_page()
        self.pg.on("console", lambda m: self.errors.append(m.text)
                   if m.type == "error" else None)
        self.pg.on("pageerror", lambda e: self.errors.append(str(e)))
        self.base, self.theme = base, theme

    def open(self):
        self.pg.goto(f"{self.base}/schedule?theme={self.theme}",
                     wait_until="domcontentloaded")
        self.pg.wait_for_selector('[data-testid="schedule-modal"]',
                                  state="visible", timeout=8000)
        self.pg.wait_for_selector('[data-testid="lab-rhythm-apply"]')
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


def _inside(p, sel):
    return p.pg.evaluate(
        """(sel) => { const e=document.querySelector(sel); if(!e) return false;
        const r=e.getBoundingClientRect();
        return r.width>0 && r.height>0 && r.left>=-1 && r.right<=innerWidth+1
          && r.top>=-1 && r.bottom<=innerHeight+1; }""",
        sel,
    )


def _mask_camera(p):
    p.pg.add_style_tag(content=(
        ".camslot,.camimg,video{visibility:hidden!important}"
        ".camwrap{background:#111!important}"
    ))


@pytest.mark.parametrize("name,w,h", VIEWPORTS)
def test_schedule_quiet_hours_layout_and_hydrate(mk, name, w, h):
    p = mk(w, h).open()
    p.pg.wait_for_timeout(400)
    assert p.errors == []
    assert _no_overflow(p), f"horizontal overflow at {w}x{h}"
    assert p.pg.locator(".btn-estop").count() >= 1
    apply_btn = p.pg.locator('[data-testid="lab-rhythm-apply"]')
    assert apply_btn.is_visible()
    # Hydrated quiet-hours band from the synthetic store (20:00–08:00).
    p.pg.wait_for_function(
        """() => {
          const segs = [...document.querySelectorAll(
            '[data-testid^="lab-rhythm-seg-sleep-"] .rh-seg-time')];
          const t = segs.map(s => s.textContent || '').join(' ');
          return t.includes('20:00') && (t.includes('08:00') || t.includes('24:00'));
        }""",
        timeout=5000,
    )
    if w <= 390:
        box = apply_btn.bounding_box()
        assert box and box["height"] >= 44
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(path=str(Path(SHOTS) / f"schedule_{name}.png"),
                        full_page=False)


def test_schedule_apply_omits_volume_pct_and_keeps_level(mk):
    p = mk(1280, 720).open()
    p.pg.wait_for_selector('[data-testid="lab-rhythm-sync"]')
    p.pg.wait_for_timeout(300)
    p.pg.click('[data-testid="lab-rhythm-apply"]')
    p.pg.wait_for_timeout(400)
    nv_posts = [body for method, url, body in p.posts
                if method == "POST" and "night_volume" in url]
    assert nv_posts, f"Apply did not POST /night_volume; posts={p.posts}"
    body = json.loads(nv_posts[-1])
    assert "volume_pct" not in body
    assert body.get("start") == "20:00"
    assert body.get("end") in ("08:00", "08:00")
    assert p.errors == []


def test_schedule_one_light_theme_shot(mk):
    p = mk(1280, 720, "light").open()
    p.pg.wait_for_timeout(300)
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    assert _no_overflow(p) and p.errors == []
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(path=str(Path(SHOTS) / "schedule_light_laptop.png"))


# Issue follow-up: one Sleep (quiet) band. Requested viewports + one light.
SLEEP_QUIET_VIEWPORTS = [
    ("phone360", 360, 800),
    ("phone390", 390, 844),
    ("tablet_portrait", 768, 1024),
    ("laptop", 1280, 720),
    ("desktop", 1920, 1080),
]


@pytest.mark.parametrize("name,w,h", SLEEP_QUIET_VIEWPORTS)
def test_schedule_sleep_quiet_one_band(mk, name, w, h):
    p = mk(w, h).open()
    p.pg.wait_for_timeout(400)
    assert p.errors == []
    assert _no_overflow(p), f"horizontal overflow at {w}x{h}"
    assert p.pg.locator(".btn-estop").count() >= 1
    assert p.pg.locator('[data-testid="lab-rhythm-lane-sleep"]').count() == 1
    assert p.pg.locator('[data-testid="lab-rhythm-lane-quiet"]').count() == 0
    assert p.pg.locator('[data-testid="lab-rhythm-lane-guard"]').count() == 1
    body = p.pg.inner_text("body")
    assert "Sleep (quiet)" in body
    p.pg.wait_for_function(
        """() => {
          const segs = [...document.querySelectorAll(
            '[data-testid^="lab-rhythm-seg-sleep-"] .rh-seg-time')];
          const t = segs.map(s => s.textContent || '').join(' ');
          return t.includes('20:00') && (t.includes('08:00') || t.includes('24:00'));
        }""",
        timeout=5000,
    )
    apply_btn = p.pg.locator('[data-testid="lab-rhythm-apply"]')
    assert apply_btn.is_visible()
    if w <= 390:
        box = apply_btn.bounding_box()
        assert box and box["height"] >= 44
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(
            path=str(Path(SHOTS) / f"schedule_sleep_quiet_{name}.png"),
            full_page=False,
        )


def test_schedule_sleep_quiet_one_light_shot(mk):
    p = mk(1280, 720, "light").open()
    p.pg.wait_for_timeout(300)
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    assert _no_overflow(p) and p.errors == []
    assert "Sleep (quiet)" in p.pg.inner_text("body")
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(
            path=str(Path(SHOTS) / "schedule_sleep_quiet_light_laptop.png"),
        )

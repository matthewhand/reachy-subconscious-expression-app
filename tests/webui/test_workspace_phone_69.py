"""Issue #69 — real-phone QA fixes for /workspace and /glance (Galaxy S10e = 320x537 CSS px).

Covers: header fits at 320/360/390 with a fully visible >=44px E-STOP, swipe with
*real touch* events, Controls pane and mini-strip not clipped, 44px tap targets, the
Inspector scrolling on a laptop, tablet presets that match what is shown, and that
page loads of /glance, /lab and /workspace never send a non-GET request (in
particular never POST /camera/capture).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_workspace_ui_68 import (  # noqa: E402,F401
    SHOTS, _inside, _mask_camera, _no_overflow, base_url, browser, mk,
)

PHONES = [("s10e", 320, 537), ("phone360", 360, 800), ("phone390", 390, 844)]
TABS = ["talk", "state", "score", "ctl", "more"]


def live_like(p):
    """The live robot also reports daemon motors ('motors off'), which lengthens the header pill (via subconscious.motors_at_rest in /state)."""
    def _state(r):
        resp = r.fetch()
        try:
            body = resp.json()
            body.setdefault("subconscious", {})["motors_at_rest"] = True
            r.fulfill(response=resp, body=json.dumps(body))
        except Exception:  # noqa: BLE001
            r.fulfill(response=resp)
    p.ctx.route("**/state", _state)
    return p


def _tab(p, name):
    p.pg.click(f"[data-tab={name}]")
    p.pg.wait_for_function(f"WS.state().tab === '{name}'")


def _shot(p, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _rect(p, sel):
    return p.pg.evaluate("""(sel) => { const e=document.querySelector(sel); if(!e) return null;
      const r=e.getBoundingClientRect(); return {l:r.left,r:r.right,t:r.top,b:r.bottom,w:r.width,h:r.height}; }""", sel)


@pytest.mark.parametrize("name,w,h", PHONES)
def test_header_fits_and_estop_fully_visible_on_every_phone_tab(mk, name, w, h):
    p = live_like(mk(w, h)).open()
    p.pg.wait_for_function("document.querySelector('[data-live=status]').textContent.includes('motors')")
    for tab in TABS:
        _tab(p, tab)
        assert _no_overflow(p), f"overflow at {w}px on tab {tab}"
        hdr = p.pg.evaluate("(()=>{const t=document.querySelector('.top');return [t.scrollWidth,t.clientWidth]})()")
        assert hdr[0] <= hdr[1], f"header content {hdr[0]} > {hdr[1]} at {w}px"
        assert _inside(p, ".estop"), "E-STOP must be entirely on screen"
        r = _rect(p, ".estop")
        assert r["h"] >= 44 and r["w"] >= 44, r
    assert p.errors == []
    _tab(p, "talk")
    _shot(p, f"after_phone_{name}")


@pytest.mark.parametrize("name,w,h", PHONES)
def test_header_fits_with_estop_latched(mk, base_url, name, w, h):
    g = Path(os.environ["REACHY_GUARDIAN_STATE_FILE"])
    snap = json.loads(g.read_text())
    snap.update(motor_estop=True)
    g.write_text(json.dumps(snap))
    p = live_like(mk(w, h)).open(expect="E-stopped")
    p.pg.wait_for_selector(".btn.reen")
    assert _no_overflow(p)
    hdr = p.pg.evaluate("(()=>{const t=document.querySelector('.top');return [t.scrollWidth,t.clientWidth]})()")
    assert hdr[0] <= hdr[1]
    assert _inside(p, ".estop") and _inside(p, ".btn.reen")
    assert _rect(p, ".btn.reen")["h"] >= 44


def test_swipe_changes_tab_with_real_touch_events(browser, base_url):
    ctx = browser.new_context(viewport={"width": 360, "height": 800}, has_touch=True, is_mobile=True, device_scale_factor=2)
    ctx.route("**/*", lambda r: r.fulfill(status=200, content_type="application/json", body="{}")
              if r.request.method != "GET" else r.continue_())
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(f"{base_url}/workspace?theme=dark", wait_until="domcontentloaded")
    pg.wait_for_function("window.WS && document.querySelector('.phone-pane')")
    cdp = ctx.new_cdp_session(pg)

    def swipe(x0, x1, y=420, steps=8):
        pt = lambda x: [{"x": x, "y": y, "id": 1}]  # noqa: E731
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pt(x0)})
        for i in range(1, steps + 1):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": pt(x0 + (x1 - x0) * i / steps)})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        pg.wait_for_timeout(250)

    assert pg.evaluate("WS.state().tab") == "talk"
    assert pg.evaluate("getComputedStyle(document.querySelector('.phone-pane')).touchAction") == "pan-y"
    swipe(300, 60)                                   # finger moves left -> next tab
    assert pg.evaluate("WS.state().tab") == "state"
    swipe(300, 60)
    assert pg.evaluate("WS.state().tab") == "score"
    # The Score chart keeps its own horizontal scroll. Swipe the pane header.
    head = pg.locator(".phone-pane .ph").bounding_box()
    assert head
    swipe(60, 300, y=int(head["y"] + head["height"] / 2))
    assert pg.evaluate("WS.state().tab") == "state"
    swipe(200, 190)                                  # a tiny drag is not a swipe
    assert pg.evaluate("WS.state().tab") == "state"
    pg.evaluate("WS.state()")
    assert errors == []
    ctx.close()


@pytest.mark.parametrize("name,w,h", PHONES[:2])
def test_controls_and_mini_strip_do_not_clip(mk, name, w, h):
    p = mk(w, h).open()
    _tab(p, "ctl")
    bad = p.pg.evaluate("""() => {
      const pane = document.querySelector('.phone-pane').getBoundingClientRect(); const out = [];
      document.querySelectorAll('.phone-pane .ctl .btn, .phone-pane .ctl .lk, .phone-pane .ctl .lbl, .phone-pane .ctl .note').forEach(e => {
        const r = e.getBoundingClientRect();
        if (r.width && (r.right > pane.right + 0.5 || r.left < pane.left - 0.5 || e.scrollWidth > e.clientWidth + 1))
          out.push((e.textContent||'').trim().slice(0,20) + ' ' + Math.round(r.right) + '>' + Math.round(pane.right) + ' sw' + e.scrollWidth + '/' + e.clientWidth);
      });
      return out; }""")
    assert bad == [], bad
    for label in ("Statue", "Wake words", "Sleep lock"):
        assert label in p.pg.inner_text(".phone-pane .ctl")
    _shot(p, f"after_phone_{name}_controls")
    _tab(p, "talk")
    mini = p.pg.evaluate("""() => { const m = document.querySelector('.mini').getBoundingClientRect(); const out = [];
      document.querySelectorAll('.mini .mchip, .mini .status').forEach(e => { const r = e.getBoundingClientRect();
        if (r.width && (r.right > m.right - 1 || r.left < m.left)) out.push(e.textContent.trim()); }); return out; }""")
    assert mini == [], mini
    assert len(p.pg.query_selector_all(".mini .mchip")) == 2


@pytest.mark.parametrize("name,w,h", PHONES)
def test_phone_tap_targets_are_44px(mk, name, w, h):
    p = mk(w, h).open()
    small = []
    for tab, sels in {"talk": [".estop", ".mic", ".sendb"], "ctl": [".ctl .btn"]}.items():
        _tab(p, tab)
        for sel in sels:
            for r in p.pg.evaluate("""(sel) => [...document.querySelectorAll(sel)].map(e => {const r=e.getBoundingClientRect(); return [r.width, r.height, (e.textContent||e.className).trim().slice(0,16)]})""", sel):
                if r[0] < 44 or r[1] < 44:
                    small.append((sel, r))
    for t in TABS:
        r = _rect(p, f"[data-tab={t}]")
        if r["h"] < 44 or r["w"] < 44:
            small.append((t, r))
    assert small == [], small


def test_inspector_scrolls_on_laptop_and_no_tile_collapses(mk):
    p = mk(1280, 720).open()
    info = p.pg.evaluate("""() => { const pc = document.querySelector('[data-p=state] .pc');
      const tiles = [...document.querySelectorAll('[data-p=state] .tile')].map(t => t.getBoundingClientRect().height);
      return {ov: getComputedStyle(pc).overflowY, min: Math.min(...tiles), n: tiles.length, tiles: [...document.querySelectorAll('[data-p=state] .tile')].filter(t=>t.getBoundingClientRect().height<30).map(t=>t.outerHTML.slice(0,200)+getComputedStyle(t).display), sh: pc.scrollHeight, ch: pc.clientHeight}; }""")
    assert info["ov"] == "auto" and info["n"] >= 8 and info["min"] >= 30, info
    p.pg.evaluate("document.querySelector('[data-p=state] .pc').scrollTop = 9999")
    assert p.pg.evaluate("""() => { const pc = document.querySelector('[data-p=state] .pc');
      const last = [...pc.querySelectorAll('.tile')].pop().getBoundingClientRect(); const b = pc.getBoundingClientRect();
      return last.height > 0 && last.bottom <= b.bottom + 1; }"""), "last Inspector tile reachable by scrolling"


def test_tablet_landscape_presets_match_what_is_shown(mk):
    p = mk(1024, 768).open()
    assert p.state()["preset"] == "custom" and set(p.state()["vis"]) == {"talk", "state", "score"}
    p.pg.click("[data-menu=presets]")
    dis = p.pg.evaluate("[...document.querySelectorAll('.menu .mi.dis')].map(e => e.dataset.preset)")
    assert dis == ["everything"], "Everything cannot show on a tablet and must be disabled"
    p.pg.keyboard.press("Escape")
    p.pg.keyboard.press("Alt+Shift+Digit4")
    assert p.state()["preset"] != "everything"
    p.pg.keyboard.press("Alt+Shift+Digit1")
    assert p.state()["preset"] == "focus"
    assert set(p.state()["vis"]) == {"talk", "score"}, "Focus is ONE pane plus the Score strip"
    p.pg.keyboard.press("Alt+Shift+Digit3")
    assert p.state()["preset"] == "operator" and set(p.state()["vis"]) == {"ctl", "cam", "score"}
    p.pg.click(".rail [data-chip=state]")
    assert p.state()["preset"] == "custom"
    assert _no_overflow(p)


def test_tablet_portrait_everything_disabled_and_custom_label(mk):
    p = mk(768, 1024).open()
    p.pg.click("[data-menu=presets]")
    assert p.pg.evaluate("[...document.querySelectorAll('.menu .mi.dis')].map(e => e.dataset.preset)") == ["everything"]
    p.pg.keyboard.press("Escape")
    p.pg.click(".switcher [data-chip=ctl]")
    assert p.state()["preset"] == "custom"


@pytest.mark.parametrize("path", ["/workspace", "/glance", "/lab", "/settings"])
def test_page_load_never_sends_a_non_get_request(mk, path):
    """Privacy: opening a page must not capture camera frames or change anything."""
    p = mk(390, 844)
    p.pg.goto(f"{p.base}{path}", wait_until="domcontentloaded")
    p.pg.wait_for_timeout(6000)
    assert p.posts == [], f"{path} sent non-GET requests on load: {p.posts}"

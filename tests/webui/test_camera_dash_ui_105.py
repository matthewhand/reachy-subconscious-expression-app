"""Issue #105 — Camera pane leftover layout QA (headless; not a sign-off).

Viewports: 320x537, 360x800, 390x844, 768x1024, 1280x720 (operator +
everything), 1920x1080. Both live-view-off and live-view-on. Dark
screenshots plus one light. Placeholder frame only — no home images,
secrets, or LAN IPs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.guardian import statue_peek  # noqa: E402
from tests.webui.test_workspace_ui_68 import (  # noqa: E402
    _inside, _no_overflow, base_url, browser, mk,
)

VIEWPORTS = [
    ("s10e", 320, 537, "phone", None),
    ("phone360", 360, 800, "phone", None),
    ("phone390", 390, 844, "phone", None),
    ("tablet_portrait", 768, 1024, "tablet-portrait", None),
    ("laptop_operator", 1280, 720, "laptop", "operator"),
    ("laptop_everything", 1280, 720, "laptop", "everything"),
    ("desktop", 1920, 1080, "desktop", None),
]
SHOTS = os.environ.get("REACHY_UI_SHOTS")

# 1×1 GIF — placeholder only, not a camera or home image.
_PLACEHOLDER = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x28\x28\x28"
    b"\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00"
    b"\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)

_LAYOUT_JS = r"""() => {
  const wrap = document.querySelector('.camwrap');
  const hud = document.querySelector('.camhud');
  const dash = document.querySelector('.camdash');
  const foot = document.querySelector('.camfoot');
  const slot = document.querySelector('.camslot');
  const footSpan = document.querySelector('.camfoot span');
  const liveSt = document.querySelector('[data-testid=cam-live-st]');
  const btns = [...document.querySelectorAll('.camhud .cam-live-btn, .camfoot .btn')];
  const btn = btns.find(b => {
    const cs = getComputedStyle(b);
    const r = b.getBoundingClientRect();
    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.height >= 16;
  }) || btns[0];
  const footShown = foot && getComputedStyle(foot).display !== 'none';
  const secs = [...document.querySelectorAll('.camdash .cd-sec')];
  if (!wrap || !hud || !dash || !foot) return {ok:false, why:'missing-chrome'};
  const wr = wrap.getBoundingClientRect();
  const overlap = (a, b) => {
    const A = a.getBoundingClientRect(), B = b.getBoundingClientRect();
    const ix = Math.min(A.right, B.right) - Math.max(A.left, B.left);
    const iy = Math.min(A.bottom, B.bottom) - Math.max(A.top, B.top);
    return ix > 1 && iy > 1;
  };
  const fullyIn = (el, host) => {
    if (!el) return false;
    const r = el.getBoundingClientRect(), h = host.getBoundingClientRect();
    return r.width > 0 && r.height > 0
      && r.left >= h.left - 1 && r.right <= h.right + 1
      && r.top >= h.top - 1 && r.bottom <= h.bottom + 1;
  };
  const cs = getComputedStyle(dash);
  const dashClips = dash.scrollHeight > dash.clientHeight + 2
    && (cs.overflowY === 'auto' || cs.overflowY === 'scroll');
  const ids = secs.map(s => s.getAttribute('data-testid'));
  const hidden = secs.filter(s => {
    const r = s.getBoundingClientRect();
    return r.height < 2 || r.width < 2;
  }).map(s => s.getAttribute('data-testid'));
  const overlaps = [];
  if (overlap(hud, dash)) overlaps.push('hud-dash');
  if (footShown && overlap(dash, foot)) overlaps.push('dash-foot');
  if (footShown && overlap(hud, foot)) overlaps.push('hud-foot');
  if (slot && overlap(hud, slot)) overlaps.push('hud-slot');
  const truncated = footSpan && getComputedStyle(footSpan).display !== 'none'
    && footSpan.scrollWidth > footSpan.clientWidth + 1;
  const slotR = slot ? slot.getBoundingClientRect() : {height:0,width:0};
  const live = !!document.querySelector('.camwrap.live') || !!document.querySelector('.camimg');
  const stShown = liveSt && getComputedStyle(liveSt).display !== 'none'
    && liveSt.getBoundingClientRect().height > 0;
  const gapBelowFoot = footShown
    ? (wr.bottom - foot.getBoundingClientRect().bottom) : 0;
  const btnCs = btn ? getComputedStyle(btn) : null;
  return {
    ok: true,
    wrap: {w: wr.width, h: wr.height},
    dashClips,
    dashOverflow: cs.overflowY,
    ids,
    hidden,
    overlaps,
    truncated: !!truncated,
    footShown: !!footShown,
    footText: (footShown && footSpan && getComputedStyle(footSpan).display !== 'none')
      ? (footSpan.textContent || '') : '',
    liveStText: stShown ? (liveSt.textContent || '').trim() : '',
    liveStShown: !!stShown,
    btnIn: !!(btn && btn.getBoundingClientRect().height >= 20
      && getComputedStyle(btn).display !== 'none'
      && getComputedStyle(btn).visibility !== 'hidden'),
    btnText: btn ? (btn.textContent || '').trim() : '',
    btnBg: btnCs ? btnCs.backgroundColor : '',
    slotH: slotR.height,
    slotW: slotR.width,
    live,
    camOn: !!(window.D && D.camOn),
    slack: ids.includes('cam-slack') && !hidden.includes('cam-slack'),
    track: ids.includes('cam-track') && !hidden.includes('cam-track'),
    peek: ids.includes('cam-peek') && !hidden.includes('cam-peek'),
    gate: ids.includes('cam-gate') && !hidden.includes('cam-gate'),
    gapBelowFoot,
    inView: {
      slack: fullyIn(document.querySelector('[data-testid=cam-slack]'), wrap)
        || dashClips,
      track: fullyIn(document.querySelector('[data-testid=cam-track]'), wrap)
        || dashClips,
      peek: fullyIn(document.querySelector('[data-testid=cam-peek]'), wrap)
        || dashClips,
      gate: fullyIn(document.querySelector('[data-testid=cam-gate]'), wrap)
        || dashClips,
      foot: !footShown || fullyIn(foot, wrap),
      hud: fullyIn(hud, wrap),
      btn: fullyIn(btn, wrap),
    },
  };
}"""

_CONTRAST_JS = r"""(sel) => {
  const parse = (c) => {
    const m = String(c).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
    if (!m) return null;
    return {r:+m[1], g:+m[2], b:+m[3], a: m[4] == null ? 1 : +m[4]};
  };
  const lin = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
  const lum = ({r,g,b}) => 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
  const mix = (fg, bg) => {
    const a = fg.a;
    return {r: fg.r * a + bg.r * (1 - a), g: fg.g * a + bg.g * (1 - a),
            b: fg.b * a + bg.b * (1 - a), a: 1};
  };
  const e = document.querySelector(sel);
  if (!e) return null;
  const cs = getComputedStyle(e);
  const fg = parse(cs.color);
  let bg = parse(cs.backgroundColor) || {r:0,g:0,b:0,a:0};
  let n = e;
  while (bg.a < 0.99 && n) {
    const p = n.parentElement;
    if (!p) break;
    const pb = parse(getComputedStyle(p).backgroundColor) || {r:0,g:0,b:0,a:0};
    bg = mix(bg.a ? bg : pb, pb.a ? pb : {r:255,g:255,b:255,a:1});
    n = p;
  }
  if (!fg) return null;
  const L1 = lum(fg), L2 = lum(bg);
  const ratio = (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05);
  let panel = parse(getComputedStyle(document.querySelector('.camwrap') || document.body).backgroundColor)
    || {r:21,g:22,b:34,a:1};
  if (panel.a < 0.99) {
    const body = parse(getComputedStyle(document.body).backgroundColor) || {r:10,g:10,b:16,a:1};
    panel = mix(panel, body);
  }
  const fillVsPanel = (Math.max(lum(bg), lum(panel)) + 0.05)
    / (Math.min(lum(bg), lum(panel)) + 0.05);
  return {ratio, fillVsPanel, fg, bg, panel, text: (e.textContent || '').trim()};
}"""


def _open_cam(p, cls, preset=None):
    if cls == "laptop" and preset == "operator":
        p.pg.keyboard.press("Alt+Shift+Digit3")
        p.pg.wait_for_function("WS.state().preset === 'operator'")
    elif cls == "laptop" and preset == "everything":
        p.pg.keyboard.press("Alt+Shift+Digit4")
        p.pg.wait_for_function("WS.state().preset === 'everything'")
    if cls == "phone":
        p.pg.click("[data-tab=more]")
        p.pg.click("[data-more=cam]")
    elif cls == "tablet-portrait":
        p.pg.click(".switcher [data-chip=cam]")
    elif cls == "laptop":
        if p.pg.locator("[data-p=cam]").count() == 0:
            p.pg.click(".dock [data-chip=cam]")
    p.pg.wait_for_selector("[data-testid=cam-dash]", state="attached")


def _seed_dash(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE", str(tmp_path / "peek.json"))
    monkeypatch.setenv("REACHY_WAVE_STATS_FILE", str(tmp_path / "wave.json"))
    frame = np.zeros((40, 60, 3), dtype=np.uint8)
    frame[24:, :, :] = 80
    statue_peek.write_peek_view(statue_peek.analyze_peek_view(frame))
    (tmp_path / "wave.json").write_text(json.dumps({
        "stage1_ticks": 12, "stage1_motion": 2, "pose_runs": 3, "diff_skips": 9,
        "stage1_diff_mean": 0.01, "stage1_diff_max": 0.04, "stage1_thresh": 0.02,
        "settle": True, "reseed": False,
    }))


def _mask_live(p):
    p.pg.add_style_tag(content=".camimg{visibility:hidden!important}")


def _shot(p, name):
    if not SHOTS:
        return
    Path(SHOTS).mkdir(parents=True, exist_ok=True)
    _mask_live(p)
    p.pg.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _stub_stream(p):
    p.ctx.route(
        "**/camera/stream.mjpg*",
        lambda r: r.fulfill(
            status=200, content_type="image/gif", body=_PLACEHOLDER),
    )


def _click_live(p):
    p.pg.evaluate("""() => {
      const btns = [...document.querySelectorAll('[data-do="cam:view"]')];
      const b = btns.find(x => {
        const cs = getComputedStyle(x);
        const r = x.getBoundingClientRect();
        return cs.display !== 'none' && cs.visibility !== 'hidden' && r.height >= 16;
      });
      if (b) b.click();
    }""")


def _assert_common(p, info, live):
    assert info["ok"], info
    assert info["peek"] and info["gate"] and info["slack"] and info["track"], info
    assert info["overlaps"] == [], info
    assert info["truncated"] is False, info
    missed = [k for k, v in info["inView"].items() if not v]
    assert missed == [], info
    assert info["btnIn"] is True, info
    assert info["live"] is live or info["camOn"] is live, info
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []


def _assert_live_off(info):
    assert info["camOn"] is False, info
    if info["footShown"]:
        assert "Live view off" in info["footText"], info
        assert info["gapBelowFoot"] <= 20, info
    else:
        assert info["liveStShown"] is True, info
        assert "Live off" in info["liveStText"], info
    assert info["slotH"] <= 8, info
    assert "Show" in info["btnText"], info


def _assert_live_on(info):
    assert info["camOn"] is True, info
    floor = 120 if info["wrap"]["h"] >= 280 else min(120, info["wrap"]["h"] * 0.40)
    floor = max(72, floor)
    assert info["slotH"] + 0.5 >= floor, info
    assert "Stop" in info["btnText"], info
    if info["wrap"]["h"] < 280:
        assert info["dashOverflow"] in ("auto", "scroll") or info["dashClips"], info


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_pane_live_off_layout(mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    info = p.pg.evaluate(_LAYOUT_JS)
    _assert_common(p, info, live=False)
    _assert_live_off(info)
    _shot(p, f"camera105_{name}_off")


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_pane_live_on_layout(mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_stream(p)
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === true")
    info = p.pg.evaluate(_LAYOUT_JS)
    _assert_common(p, info, live=True)
    _assert_live_on(info)
    _shot(p, f"camera105_{name}_on")


def test_show_stop_toggle(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1920, 1080).open()
    _stub_stream(p)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-dash]')")
    off = p.pg.evaluate(_LAYOUT_JS)
    assert "Show" in off["btnText"] and off["camOn"] is False, off
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === true")
    on = p.pg.evaluate(_LAYOUT_JS)
    assert "Stop" in on["btnText"], on
    assert p.pg.locator(".camimg").count() == 1
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === false")
    back = p.pg.evaluate(_LAYOUT_JS)
    assert "Show" in back["btnText"], back
    assert p.pg.locator(".camimg").count() == 0


def test_show_button_fill_distinct_and_aa(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720).open()
    _open_cam(p, "laptop", "operator")
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-dash]')")
    c = p.pg.evaluate(_CONTRAST_JS, ".camfoot .btn")
    assert c and c["ratio"] >= 4.5, c
    assert c["fillVsPanel"] >= 1.4, c


def test_camera_pane_light_laptop(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _open_cam(p, "laptop", "operator")
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    info = p.pg.evaluate(_LAYOUT_JS)
    _assert_common(p, info, live=False)
    _assert_live_off(info)
    c = p.pg.evaluate(_CONTRAST_JS, ".camfoot .btn")
    assert c and c["ratio"] >= 4.5, c
    assert c["fillVsPanel"] >= 1.4, c
    _shot(p, "camera105_light_laptop")

"""Issue #103 — Camera pane layout QA (headless; not a phone/desktop sign-off).

Viewports: 320x537, 360x800, 390x844, 768x1024, 1280x720 (operator +
everything), 1920x1080. Dark screenshots plus one light. Placeholder
camera frame only — no home images, secrets, or LAN IPs.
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
    _inside, _no_overflow, base_url, browser, mk,  # noqa: F401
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

_LAYOUT_JS = r"""() => {
  const wrap = document.querySelector('.camwrap');
  const hud = document.querySelector('.camhud');
  const dash = document.querySelector('.camdash');
  const foot = document.querySelector('.camfoot');
  const slot = document.querySelector('.camslot');
  const footSpan = document.querySelector('.camfoot span');
  const btns = [...document.querySelectorAll('.camhud .cam-live-btn, .camfoot .btn')];
  const btn = btns.find(b => getComputedStyle(b).display !== 'none') || btns[0];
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
  const truncated = footSpan && getComputedStyle(footSpan).display !== 'none'
    && footSpan.scrollWidth > footSpan.clientWidth + 1;
  const slotH = slot ? slot.getBoundingClientRect().height : 0;
  const live = !!document.querySelector('.camimg');
  const pills = [...hud.querySelectorAll('.pill')].map(p => ({
    t: (p.textContent || '').trim().toLowerCase(),
    w: p.getBoundingClientRect().width,
    h: p.getBoundingClientRect().height,
    vis: getComputedStyle(p).display !== 'none'
      && p.getBoundingClientRect().height > 0,
  }));
  return {
    ok: true,
    wrap: {w: wr.width, h: wr.height},
    dashClips,
    dashOverflow: cs.overflowY,
    ids,
    hidden,
    overlaps,
    truncated: !!truncated,
    footText: (footShown && footSpan && getComputedStyle(footSpan).display !== 'none')
      ? (footSpan.textContent || '') : '',
    btnIn: !!(btn && btn.getBoundingClientRect().height >= 20
      && getComputedStyle(btn).display !== 'none'
      && getComputedStyle(btn).visibility !== 'hidden'),
    slotH,
    live,
    pills,
    slack: ids.includes('cam-slack') && !hidden.includes('cam-slack'),
    track: ids.includes('cam-track') && !hidden.includes('cam-track'),
    peek: ids.includes('cam-peek') && !hidden.includes('cam-peek'),
    gate: ids.includes('cam-gate') && !hidden.includes('cam-gate'),
    inView: {
      slack: fullyIn(document.querySelector('[data-testid=cam-slack]'), wrap),
      track: fullyIn(document.querySelector('[data-testid=cam-track]'), wrap),
      peek: fullyIn(document.querySelector('[data-testid=cam-peek]'), wrap),
      gate: fullyIn(document.querySelector('[data-testid=cam-gate]'), wrap),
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
  return {ratio, fg, bg, text: (e.textContent || '').trim()};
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


def _show_rtsp(p):
    p.pg.evaluate("""() => {
      if (typeof D === 'undefined') return;
      D.cam = Object.assign({}, D.cam || {}, {enabled: true, rtsp_running: true});
      if (typeof paintCam === 'function') paintCam();
    }""")


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_pane_no_clip_or_overlap(mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    _show_rtsp(p)
    info = p.pg.evaluate(_LAYOUT_JS)
    assert info["ok"], info
    assert info["peek"] and info["gate"] and info["slack"] and info["track"], info
    assert info["overlaps"] == [], info
    assert info["dashClips"] is False, info
    assert info["hidden"] == [], info
    assert info["truncated"] is False, info
    missed = [k for k, v in info["inView"].items() if not v]
    assert missed == [], info
    assert "Live view is off —" not in info["footText"]
    if info["footText"]:
        assert "Live view off" in info["footText"] or "Live view" in info["footText"]
    assert info["btnIn"] is True, info
    assert info["live"] is False
    if not info["live"]:
        limit = 8 if (cls == "laptop" and preset == "everything") else 40
        assert info["slotH"] <= limit, info
    rtsp = [x for x in info["pills"] if "rtsp" in x["t"]]
    assert rtsp and rtsp[0]["vis"], info
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera103_{name}")


def test_camera_pane_light_laptop_contrast(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _open_cam(p, "laptop", "operator")
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    info = p.pg.evaluate(_LAYOUT_JS)
    assert info["ok"] and info["overlaps"] == [] and info["truncated"] is False, info
    c = p.pg.evaluate(_CONTRAST_JS, ".camfoot .btn")
    assert c and c["ratio"] >= 4.5, c
    assert _no_overflow(p) and p.errors == []
    _shot(p, "camera103_light_laptop")


def test_gate_shows_na_when_wave_stats_absent(mk, monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_WAVE_STATS_FILE", raising=False)
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE", str(tmp_path / "peek.json"))
    p = mk(1920, 1080).open()
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-gate]')")
    na = p.pg.locator("[data-testid=cam-gate-na]")
    assert na.count() == 1
    assert "n/a" in na.inner_text().lower()


def test_track_row_always_renders(mk):
    p = mk(1920, 1080).open()
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-track]')")
    txt = p.pg.inner_text("[data-testid=cam-track]").upper()
    assert "TRACK" in txt and "FINE" in txt

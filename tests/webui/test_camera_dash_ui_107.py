"""Issue #107 — Camera pane live-view geometry (headless; not a sign-off).

The #106 screenshots looked fine because tests used a 1×1 GIF. Real 16:9
frames overflowed the slot and stats were clipped mid-row. These assertions
use a 16:9 placeholder and check the rendered boxes.

Viewports: 320x537, 360x800, 390x844, 768x1024, 1280x720 (operator +
everything), 1920x1080. Live off and on. One light shot.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import cv2
import numpy as np
import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.guardian import statue_peek  # noqa: E402
from tests.webui.test_camera_dash_ui_105 import (  # noqa: E402
    VIEWPORTS, _CONTRAST_JS, _click_live, _open_cam, _seed_dash,
)
from tests.webui.test_workspace_ui_68 import (  # noqa: E402
    _inside, _no_overflow, base_url, browser, mk,
)

SHOTS = os.environ.get("REACHY_UI_SHOTS")


def _placeholder_16x9() -> bytes:
    """Flat 16:9 gray JPEG — not a camera or home image."""
    frame = np.full((90, 160, 3), 42, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", frame)
    assert ok
    return buf.tobytes()


_GEO_JS = r"""() => {
  const wrap = document.querySelector('.camwrap');
  const hud = document.querySelector('.camhud');
  const dash = document.querySelector('.camdash');
  const foot = document.querySelector('.camfoot');
  const slot = document.querySelector('.camslot');
  const img = document.querySelector('.camimg');
  const liveSt = document.querySelector('[data-testid=cam-live-st]');
  const btns = [...document.querySelectorAll('.camhud .cam-live-btn, .camfoot .btn')];
  const btn = btns.find(b => {
    const cs = getComputedStyle(b);
    const r = b.getBoundingClientRect();
    return cs.display !== 'none' && cs.visibility !== 'hidden' && r.height >= 16;
  }) || btns[0];
  if (!wrap || !hud || !dash || !foot) return {ok:false, why:'missing-chrome'};
  const wr = wrap.getBoundingClientRect();
  const sr = slot ? slot.getBoundingClientRect() : {width:0,height:0,top:0,left:0,right:0,bottom:0};
  const footShown = foot && getComputedStyle(foot).display !== 'none';
  const overlap = (a, b) => {
    const A = a.getBoundingClientRect(), B = b.getBoundingClientRect();
    const ix = Math.min(A.right, B.right) - Math.max(A.left, B.left);
    const iy = Math.min(A.bottom, B.bottom) - Math.max(A.top, B.top);
    return ix > 1 && iy > 1;
  };
  const overlaps = [];
  if (overlap(hud, dash)) overlaps.push('hud-dash');
  if (footShown && overlap(dash, foot)) overlaps.push('dash-foot');
  if (footShown && overlap(hud, foot)) overlaps.push('hud-foot');
  if (slot && getComputedStyle(slot).display !== 'none' && overlap(hud, slot)) overlaps.push('hud-slot');

  let pic = null;
  if (img) {
    const ir = img.getBoundingClientRect();
    pic = {
      w: ir.width, h: ir.height,
      slotW: sr.width, slotH: sr.height,
      natW: img.naturalWidth, natH: img.naturalHeight,
      inside: ir.width > 0 && ir.height > 0
        && ir.left >= sr.left - 1 && ir.right <= sr.right + 1
        && ir.top >= sr.top - 1 && ir.bottom <= sr.bottom + 1,
    };
  }

  const rows = [...document.querySelectorAll('.camdash .cd-sec')].map(s => {
    const r = s.getBoundingClientRect();
    const cs = getComputedStyle(s);
    const hidden = cs.display === 'none' || cs.visibility === 'hidden'
      || r.height < 2 || r.width < 2;
    const ix = Math.min(r.right, wr.right) - Math.max(r.left, wr.left);
    const iy = Math.min(r.bottom, wr.bottom) - Math.max(r.top, wr.top);
    const interH = (ix > 0 && iy > 0) ? iy : 0;
    const fully = !hidden
      && r.top >= wr.top - 1 && r.bottom <= wr.bottom + 1
      && r.left >= wr.left - 1 && r.right <= wr.right + 1;
    const fullyOut = hidden || interH < 2;
    return {
      id: s.getAttribute('data-testid'),
      h: r.height,
      interH,
      fully,
      fullyOut,
      cut: !fully && !fullyOut,
    };
  });

  const dashR = dash.getBoundingClientRect();
  const footR = foot.getBoundingClientRect();
  const gapAboveFoot = footShown ? (footR.top - dashR.bottom) : 0;
  const gapBelowFoot = footShown ? (wr.bottom - footR.bottom) : 0;
  const stShown = liveSt && getComputedStyle(liveSt).display !== 'none'
    && liveSt.getBoundingClientRect().height > 0;
  const footSpan = document.querySelector('.camfoot span');
  return {
    ok: true,
    wrap: {w: wr.width, h: wr.height},
    slotH: sr.height,
    slotW: sr.width,
    pic,
    rows,
    cut: rows.filter(r => r.cut).map(r => r.id),
    overlaps,
    footShown: !!footShown,
    gapAboveFoot,
    gapBelowFoot,
    footText: (footShown && footSpan) ? (footSpan.textContent || '') : '',
    liveStShown: !!stShown,
    liveStText: stShown ? (liveSt.textContent || '').trim() : '',
    btnText: btn ? (btn.textContent || '').trim() : '',
    camOn: !!(window.D && D.camOn),
  };
}"""


def _stub_16x9(p):
    body = _placeholder_16x9()
    p.ctx.route(
        "**/camera/stream.mjpg*",
        lambda r: r.fulfill(
            status=200, content_type="image/jpeg", body=body),
    )


def _shot(p, name):
    if not SHOTS:
        return
    Path(SHOTS).mkdir(parents=True, exist_ok=True)
    p.pg.add_style_tag(content=".camimg{visibility:hidden!important}")
    p.pg.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _assert_rows_not_cut(info):
    assert info["ok"], info
    assert info["cut"] == [], info
    assert info["overlaps"] == [], info
    for row in info["rows"]:
        assert row["fully"] or row["fullyOut"], row


def _assert_off_geometry(info):
    assert info["camOn"] is False, info
    if info["footShown"]:
        assert "Live view off" in info["footText"], info
        assert info["gapAboveFoot"] <= 24, info
        assert info["gapBelowFoot"] <= 24, info
    else:
        assert info["liveStShown"] is True, info
        assert "Live off" in info["liveStText"], info
    assert info["slotH"] <= 8, info
    assert "Show" in info["btnText"], info


def _assert_on_geometry(info):
    assert info["camOn"] is True, info
    assert info["pic"], info
    assert info["pic"]["natW"] >= 16 and info["pic"]["natH"] >= 9, info
    assert info["pic"]["inside"] is True, info
    assert info["pic"]["h"] <= info["pic"]["slotH"] + 1, info
    assert "Stop" in info["btnText"], info
    visible = [r for r in info["rows"] if r["fully"]]
    assert visible, info


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_geometry_live_off(mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    info = p.pg.evaluate(_GEO_JS)
    _assert_rows_not_cut(info)
    _assert_off_geometry(info)
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera107_{name}_off")


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_geometry_live_on(mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_16x9(p)
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === true && document.querySelector('.camimg')")
    p.pg.wait_for_function(
        "const i=document.querySelector('.camimg'); i && i.naturalWidth > 0")
    info = p.pg.evaluate(_GEO_JS)
    _assert_rows_not_cut(info)
    _assert_on_geometry(info)
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera107_{name}_on")


def test_show_fill_vs_panel_is_3_to_1_light(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _open_cam(p, "laptop", "operator")
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-dash]')")
    info = p.pg.evaluate(_GEO_JS)
    _assert_rows_not_cut(info)
    _assert_off_geometry(info)
    c = p.pg.evaluate(_CONTRAST_JS, ".camfoot .btn")
    assert c and c["ratio"] >= 4.5, c
    assert c["fillVsPanel"] >= 3.0, c
    _shot(p, "camera107_light_laptop")


def test_show_stop_still_toggles(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1920, 1080).open()
    _stub_16x9(p)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-dash]')")
    assert "Show" in p.pg.evaluate(_GEO_JS)["btnText"]
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === true")
    on = p.pg.evaluate(_GEO_JS)
    assert "Stop" in on["btnText"], on
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === false")
    assert "Show" in p.pg.evaluate(_GEO_JS)["btnText"]

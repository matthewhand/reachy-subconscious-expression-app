"""Issue #109 — Camera tile live width / off shrink / details (headless).

#108 QA failed only on 1280×720 Everything: the live box was 510×56 and the
16:9 picture was 99×56. These assertions require a ≥240px-wide picture, a
≤24px gap below the pane content when live is off, and compact-row details
reachable via title or tap-to-expand.

Viewports: 320x537, 360x800, 390x844, 768x1024, 1280x720 (operator +
everything), 1920x1080. Live off and on. One light shot. 16:9 placeholder
only. A headless pass is not a sign-off.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_camera_dash_ui_105 import (  # noqa: E402
    VIEWPORTS, _CONTRAST_JS, _click_live, _open_cam, _seed_dash,
)
from tests.webui.test_camera_dash_ui_107 import (  # noqa: E402
    _GEO_JS, _assert_off_geometry, _assert_on_geometry, _assert_rows_not_cut,
    _stub_16x9,
)
from tests.webui.test_workspace_ui_68 import (  # noqa: E402
    _inside, _no_overflow, base_url, browser, mk,  # noqa: F401
)

SHOTS = os.environ.get("REACHY_UI_SHOTS")

_DETAIL_NEEDLES = (
    "roll", "unif", "clear", "pose", "Δ", "th", "share", "spd", "rec", "pending",
)

_PANE_JS = r"""() => {
  const pane = document.querySelector('.pane[data-p=cam]')
    || document.querySelector('.phone-pane');
  const wrap = document.querySelector('.camwrap');
  const dash = document.querySelector('.camdash');
  const foot = document.querySelector('.camfoot');
  const slot = document.querySelector('.camslot');
  const img = document.querySelector('.camimg');
  const more = document.querySelector('[data-do="cam:dash"]');
  const pop = document.querySelector('[data-testid=cam-dash-pop]');
  if (!pane || !wrap) return {ok:false, why:'missing-pane'};
  const pr = pane.getBoundingClientRect();
  const pb = pane.querySelector('.pb') || pane;
  const pbr = pb.getBoundingClientRect();
  const footShown = foot && getComputedStyle(foot).display !== 'none'
    && foot.getBoundingClientRect().height >= 8;
  const last = footShown ? foot : dash;
  const lr = last ? last.getBoundingClientRect() : pbr;
  const titles = [...document.querySelectorAll('.camdash .cd-sec')]
    .map(s => (s.getAttribute('title') || '').toLowerCase())
    .filter(Boolean);
  let pic = null;
  if (img) {
    const ir = img.getBoundingClientRect();
    const sr = slot ? slot.getBoundingClientRect() : ir;
    pic = {
      w: ir.width, h: ir.height,
      slotW: sr.width, slotH: sr.height,
      natW: img.naturalWidth, natH: img.naturalHeight,
      inside: ir.width > 0 && ir.height > 0
        && ir.left >= sr.left - 1 && ir.right <= sr.right + 1
        && ir.top >= sr.top - 1 && ir.bottom <= sr.bottom + 1,
    };
  }
  const moreShown = !!(more && getComputedStyle(more).display !== 'none'
    && more.getBoundingClientRect().height >= 8);
  const popShown = !!(pop && getComputedStyle(pop).display !== 'none'
    && pop.getBoundingClientRect().height >= 8);
  return {
    ok: true,
    paneH: pr.height,
    pbH: pbr.height,
    gapBelowContent: pbr.bottom - lr.bottom,
    titles,
    titleBlob: titles.join(' · '),
    moreShown,
    popShown,
    popText: popShown ? (pop.textContent || '') : '',
    pic,
    camOn: !!(window.D && D.camOn),
    camDashOpen: !!(window.D && D.camDashOpen),
  };
}"""


def _shot(p, name):
    if not SHOTS:
        return
    Path(SHOTS).mkdir(parents=True, exist_ok=True)
    p.pg.add_style_tag(content=".camimg{visibility:hidden!important}")
    p.pg.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _open_live(p, cls, preset):
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    _click_live(p)
    p.pg.wait_for_function("window.D && D.camOn === true && document.querySelector('.camimg')")
    p.pg.wait_for_function(
        "const i=document.querySelector('.camimg'); i && i.naturalWidth > 0")


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_live_picture_at_least_240_wide(
        mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_16x9(p)
    _open_live(p, cls, preset)
    geo = p.pg.evaluate(_GEO_JS)
    _assert_rows_not_cut(geo)
    _assert_on_geometry(geo)
    info = p.pg.evaluate(_PANE_JS)
    assert info["ok"] and info["pic"], info
    assert info["pic"]["inside"] is True, info
    assert info["pic"]["w"] + 0.5 >= 240, info
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera109_{name}_on")


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_camera_off_pane_hugs_content(
        mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _open_cam(p, cls, preset)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    geo = p.pg.evaluate(_GEO_JS)
    _assert_rows_not_cut(geo)
    _assert_off_geometry(geo)
    info = p.pg.evaluate(_PANE_JS)
    assert info["ok"], info
    assert info["camOn"] is False, info
    peek = p.pg.evaluate("""() => {
      const s = document.querySelector('[data-testid=cam-peek]');
      if (!s) return null;
      const r = s.getBoundingClientRect();
      return {w: r.width, h: r.height};
    }""")
    assert peek and peek["h"] >= 8 and peek["w"] >= 40, peek
    # Phone is one full-screen card; the 137–423px hole is the tiled panes.
    if cls != "phone":
        assert info["gapBelowContent"] <= 24, info
        assert info["paneH"] >= 80, info
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera109_{name}_off")


def test_live_compact_details_via_title_or_expand(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720).open()
    _stub_16x9(p)
    _open_live(p, "laptop", "everything")
    info = p.pg.evaluate(_PANE_JS)
    blob = (info.get("titleBlob") or "").lower()
    for n in ("roll", "unif", "pose", "share", "spd", "rec", "pending", "th"):
        assert n in blob, (n, info)
    assert "clear" in blob or "occ" in blob, info
    assert info["moreShown"] is True, info
    p.pg.evaluate("""() => {
      const b = document.querySelector('[data-do="cam:dash"]');
      if (b) b.click();
    }""")
    p.pg.wait_for_function("window.D && D.camDashOpen === true")
    opened = p.pg.evaluate(_PANE_JS)
    text = ((opened.get("popText") or "") + " " + (opened.get("titleBlob") or "")).lower()
    for n in _DETAIL_NEEDLES:
        if n == "roll":
            assert "roll" in text or " r " in text or "· r" in text, opened
        elif n == "clear":
            assert "clear" in text or "occ" in text, opened
        else:
            assert n.lower() in text, (n, opened)
    _shot(p, "camera109_laptop_everything_details")


def test_show_fill_vs_panel_is_3_to_1_light(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _open_cam(p, "laptop", "operator")
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-dash]')")
    geo = p.pg.evaluate(_GEO_JS)
    _assert_rows_not_cut(geo)
    _assert_off_geometry(geo)
    info = p.pg.evaluate(_PANE_JS)
    assert info["gapBelowContent"] <= 24, info
    c = p.pg.evaluate(_CONTRAST_JS, ".camfoot .btn")
    assert c and c["ratio"] >= 4.5, c
    assert c["fillVsPanel"] >= 3.0, c
    _shot(p, "camera109_light_laptop")

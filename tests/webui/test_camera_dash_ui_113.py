"""Issue #113 — Camera follow-up geometry (headless; not a sign-off).

#110 QA: More popover clipped (Peek/Gate hidden), phone-off still hollow,
768 Custom left a 413px slot gap, 1280 Everything cut Inspector MOTORS.

16:9 placeholder only. Keep #109: live tile 250px, picture ≥240px wide.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_camera_dash_ui_105 import (  # noqa: E402
    _click_live, _open_cam, _seed_dash,
)
from tests.webui.test_camera_dash_ui_107 import _stub_16x9  # noqa: E402
from tests.webui.test_camera_dash_ui_109 import (  # noqa: E402
    _PANE_JS, _open_live, _shot,
)
from tests.webui.test_workspace_ui_68 import (  # noqa: E402
    _inside, _no_overflow, base_url, browser, mk,
)

SHOTS = os.environ.get("REACHY_UI_SHOTS")

_POP_JS = r"""() => {
  const pane = document.querySelector('.pane[data-p=cam]')
    || document.querySelector('.phone-pane');
  const pop = document.querySelector('[data-testid=cam-dash-pop]');
  if (!pane || !pop) return {ok:false, why:'missing-pop'};
  const host = pane.querySelector('.pb') || pane;
  const pr = host.getBoundingClientRect();
  const rr = pop.getBoundingClientRect();
  const inside = rr.top >= pr.top - 1 && rr.bottom <= pr.bottom + 1
    && rr.left >= pr.left - 1 && rr.right <= pr.right + 1;
  const vis = (sel) => {
    const el = pop.querySelector(sel);
    if (!el) return {ok:false};
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const hidden = cs.display === 'none' || cs.visibility === 'hidden'
      || r.height < 8 || r.width < 8;
    const ix = Math.min(r.right, pr.right) - Math.max(r.left, pr.left);
    const iy = Math.min(r.bottom, pr.bottom) - Math.max(r.top, pr.top);
    const inPane = !hidden && ix > 8 && iy > 8;
    const inPop = r.top >= rr.top - 1 && r.bottom <= rr.bottom + 1;
    return {ok:true, hidden, h:r.height, inPane, inPop, id:sel};
  };
  return {
    ok: true,
    pop: {w: rr.width, h: rr.height, top: rr.top},
    pane: {w: pr.width, h: pr.height},
    inside,
    scrollable: pop.scrollHeight > pop.clientHeight + 2,
    peek: vis('[data-testid=cam-peek]'),
    gate: vis('[data-testid=cam-gate]'),
    track: vis('[data-testid=cam-track]'),
    slack: vis('[data-testid=cam-slack]'),
  };
}"""

_SLOT_JS = r"""() => {
  const pane = document.querySelector('.pane[data-p=cam]')
    || document.querySelector('.phone-pane');
  const score = document.querySelector('.pane[data-p=score]');
  if (!pane) return {ok:false};
  const host = pane.parentElement;
  const pr = pane.getBoundingClientRect();
  const hr = host ? host.getBoundingClientRect() : pr;
  const sr = score ? score.getBoundingClientRect() : null;
  return {
    ok: true,
    paneH: pr.height,
    slotH: hr.height,
    slotGap: hr.height - pr.height,
    gapToScore: sr ? (sr.top - pr.bottom) : null,
  };
}"""

_MOTORS_JS = r"""() => {
  const pane = document.querySelector('.pane[data-p=state]');
  if (!pane) return {ok:false, why:'no-state'};
  const tiles = [...pane.querySelectorAll('.tile')];
  const motors = tiles.find(t => {
    const k = t.querySelector('.k span');
    return k && /motors/i.test(k.textContent || '');
  });
  if (!motors) return {ok:false, why:'no-motors'};
  const pr = pane.getBoundingClientRect();
  const r = motors.getBoundingClientRect();
  const v = motors.querySelector('.v');
  const vr = v ? v.getBoundingClientRect() : r;
  const fully = r.top >= pr.top - 1 && r.bottom <= pr.bottom + 1
    && vr.height >= 10 && vr.bottom <= r.bottom + 1;
  return {
    ok: true,
    paneH: pr.height,
    motorsH: r.height,
    valueH: vr.height,
    value: (v && v.textContent || '').trim(),
    fully,
  };
}"""


def _open_more(p):
    p.pg.evaluate("""() => {
      const b = document.querySelector('[data-do="cam:dash"]');
      if (b) b.click();
    }""")
    p.pg.wait_for_function(
        "window.D && D.camDashOpen === true && document.querySelector('[data-testid=cam-dash-pop]')",
        timeout=5000,
    )


@pytest.mark.parametrize("name,w,h,cls,preset", [
    ("s10e", 320, 537, "phone", None),
    ("laptop_everything", 1280, 720, "laptop", "everything"),
    ("desktop", 1920, 1080, "desktop", None),
])
def test_more_popover_stays_in_pane_with_peek_and_gate(
        mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_16x9(p)
    _open_live(p, cls, preset)
    _open_more(p)
    info = p.pg.evaluate(_POP_JS)
    assert info["ok"], info
    assert info["inside"] is True, info
    for key in ("peek", "gate"):
        row = info[key]
        assert row["ok"] and not row["hidden"], (key, info)
        assert row["inPop"] is True, (key, info)
        assert row["inPane"] or info["scrollable"], (key, info)
    if info["scrollable"]:
        p.pg.evaluate("""() => {
          const pop = document.querySelector('[data-testid=cam-dash-pop]');
          const peek = pop && pop.querySelector('[data-testid=cam-peek]');
          if (peek) peek.scrollIntoView({block:'nearest'});
        }""")
        shown = p.pg.evaluate(_POP_JS)
        assert shown["peek"]["inPane"] is True, shown
        assert shown["gate"]["inPane"] or shown["scrollable"], shown
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera113_{name}_more")


@pytest.mark.parametrize("name,w,h", [
    ("s10e", 320, 537),
    ("phone360", 360, 800),
    ("phone390", 390, 844),
])
def test_phone_off_hugs_content(mk, monkeypatch, tmp_path, name, w, h):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _open_cam(p, "phone", None)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    info = p.pg.evaluate(_PANE_JS)
    assert info["ok"] and info["camOn"] is False, info
    assert info["gapBelowContent"] <= 24, info
    peek = p.pg.evaluate("""() => {
      const s = document.querySelector('[data-testid=cam-peek]');
      const r = s && s.getBoundingClientRect();
      return r ? {w:r.width,h:r.height} : null;
    }""")
    assert peek and peek["h"] >= 8 and peek["w"] >= 40, peek
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera113_{name}_off")


def test_tablet_custom_off_slot_hugs_before_score(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(768, 1024).open()
    _open_cam(p, "tablet-portrait", None)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    info = p.pg.evaluate(_SLOT_JS)
    assert info["ok"], info
    assert info["paneH"] >= 80, info
    assert info["slotGap"] <= 24, info
    assert info["gapToScore"] is not None and info["gapToScore"] <= 24, info
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, "camera113_tablet_custom_off")


def test_laptop_everything_live_keeps_motors_row(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720).open()
    _stub_16x9(p)
    _open_live(p, "laptop", "everything")
    cam = p.pg.evaluate(_PANE_JS)
    assert cam["ok"] and cam["pic"] and cam["pic"]["w"] + 0.5 >= 240, cam
    motors = p.pg.evaluate(_MOTORS_JS)
    assert motors["ok"], motors
    assert motors["paneH"] + 0.5 >= 143, motors
    assert motors["fully"] is True, motors
    assert motors["value"], motors
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, "camera113_laptop_everything_motors")

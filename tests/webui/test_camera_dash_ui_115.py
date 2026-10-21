"""Issue #115 — Score lanes + compact More cards (headless; not a sign-off).

#114 QA: live Camera at 1280/1920 pinned Score to 200px (Now · Rest chip,
no lanes). More cards stayed 88px at 360/390/768.

16:9 placeholder only. Keep #109/#113: picture ≥240px, Inspector MOTORS,
popover inside the pane.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_camera_dash_ui_105 import _seed_dash  # noqa: E402
from tests.webui.test_camera_dash_ui_107 import _stub_16x9  # noqa: E402
from tests.webui.test_camera_dash_ui_109 import _open_live, _shot  # noqa: E402
from tests.webui.test_camera_dash_ui_113 import _MOTORS_JS, _open_more  # noqa: E402
from tests.webui.test_workspace_ui_68 import (  # noqa: E402
    _inside, _no_overflow, base_url, browser, mk,
)

SHOTS = os.environ.get("REACHY_UI_SHOTS")

_SCORE_JS = r"""() => {
  const pane = document.querySelector('.pane[data-p=score]');
  if (!pane) return {ok:false, why:'no-score'};
  const pr = pane.getBoundingClientRect();
  const mini = pane.querySelector('.score-mini');
  const miniShown = !!(mini && getComputedStyle(mini).display !== 'none'
    && mini.getBoundingClientRect().height >= 8);
  const lanes = ['moves','sense','say','tl'].map(k => {
    const el = pane.querySelector('.lane.' + k);
    if (!el) return {k, ok:false};
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const hidden = cs.display === 'none' || cs.visibility === 'hidden'
      || r.height < 8 || r.width < 8;
    return {k, ok:true, hidden, h:r.height, w:r.width};
  });
  return {
    ok: true,
    paneH: pr.height,
    miniShown,
    miniText: miniShown ? (mini.textContent || '').trim() : '',
    lanes,
  };
}"""

_CARD_JS = r"""() => {
  const pop = document.querySelector('[data-testid=cam-dash-pop]');
  if (!pop) return {ok:false};
  const cards = [...pop.querySelectorAll('.cd-sec')].map(s => {
    const r = s.getBoundingClientRect();
    return {id: s.getAttribute('data-testid'), h: r.height, w: r.width};
  });
  return {ok:true, cards, maxH: Math.max(0, ...cards.map(c => c.h))};
}"""


@pytest.mark.parametrize("name,w,h,cls,preset", [
    ("laptop_everything", 1280, 720, "laptop", "everything"),
    ("desktop", 1920, 1080, "desktop", None),
])
def test_live_camera_keeps_score_lanes(
        mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_16x9(p)
    _open_live(p, cls, preset)
    info = p.pg.evaluate(_SCORE_JS)
    assert info["ok"], info
    assert info["miniShown"] is False, info
    assert info["paneH"] + 0.5 >= 210, info
    missing = [ln["k"] for ln in info["lanes"] if not ln["ok"] or ln["hidden"]]
    assert missing == [], info
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera115_{name}_score")


@pytest.mark.parametrize("name,w,h,cls,preset", [
    ("phone360", 360, 800, "phone", None),
    ("phone390", 390, 844, "phone", None),
    ("tablet_portrait", 768, 1024, "tablet-portrait", None),
])
def test_more_popover_cards_are_compact(
        mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_16x9(p)
    _open_live(p, cls, preset)
    _open_more(p)
    info = p.pg.evaluate(_CARD_JS)
    assert info["ok"] and info["cards"], info
    # 5.5rem stretch is ~88px and mostly empty. Phone GATE wraps (~72px);
    # tablet stays on one line.
    limit = 80 if cls == "phone" else 52
    assert info["maxH"] <= limit, info
    assert all(not (80 <= c["h"] <= 96) for c in info["cards"]), info
    ids = {c["id"] for c in info["cards"]}
    assert {"cam-peek", "cam-gate"} <= ids, info
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera115_{name}_more")


def test_laptop_everything_still_keeps_motors_and_picture(
        mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720).open()
    _stub_16x9(p)
    _open_live(p, "laptop", "everything")
    pic = p.pg.evaluate("""() => {
      const i = document.querySelector('.camimg');
      if (!i) return null;
      const r = i.getBoundingClientRect();
      return {w:r.width, h:r.height};
    }""")
    assert pic and pic["w"] + 0.5 >= 240, pic
    motors = p.pg.evaluate(_MOTORS_JS)
    assert motors["ok"] and motors["fully"] and motors["paneH"] + 0.5 >= 143, motors
    score = p.pg.evaluate(_SCORE_JS)
    assert score["ok"] and not score["miniShown"], score
    assert _no_overflow(p)
    assert p.errors == []


def test_live_score_lanes_light_laptop(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _stub_16x9(p)
    _open_live(p, "laptop", "everything")
    score = p.pg.evaluate(_SCORE_JS)
    assert score["ok"] and not score["miniShown"], score
    missing = [ln["k"] for ln in score["lanes"] if not ln["ok"] or ln["hidden"]]
    assert missing == [], score
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, "camera115_light_laptop_score")

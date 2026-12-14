"""Issue #132 — live Camera splitter, Score floor, viewport shots.

Headless; not a sign-off. Synthetic 16:9 placeholder only. Mask the
camera area. No LAN addresses, tokens, or home paths.
"""
from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_camera_dash_ui_105 import _open_cam, _seed_dash  # noqa: E402
from tests.webui.test_camera_dash_ui_107 import _stub_16x9  # noqa: E402
from tests.webui.test_camera_dash_ui_109 import _open_live, _shot  # noqa: E402
from tests.webui.test_workspace_ui_68 import (  # noqa: E402
    _inside, _no_overflow, base_url, browser, mk,  # noqa: F401
)

VIEWPORTS = [
    ("s10e", 320, 537, "phone", None),
    ("phone360", 360, 800, "phone", None),
    ("phone390", 390, 844, "phone", None),
    ("tablet_portrait", 768, 1024, "tablet-portrait", None),
    ("tablet_landscape", 1024, 768, "tablet-landscape", None),
    ("laptop_everything", 1280, 720, "laptop", "everything"),
    ("desktop", 1920, 1080, "desktop", None),
    ("ultrawide", 2560, 1080, "ultrawide", None),
]


def _open_cam_any(p, cls, preset):
    if cls == "tablet-landscape":
        if p.pg.locator("[data-p=cam]").count() == 0:
            p.pg.click(".rail [data-chip=cam]")
        p.pg.wait_for_selector("[data-testid=cam-dash]", state="attached")
        return
    _open_cam(p, cls, preset)


def _open_live_any(p, cls, preset):
    if cls in ("tablet-landscape", "ultrawide"):
        _open_cam_any(p, cls, preset)
        from tests.webui.test_camera_dash_ui_105 import _click_live
        p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
        _click_live(p)
        p.pg.wait_for_function(
            "window.D && D.camOn === true && document.querySelector('.camimg')",
            timeout=5000,
        )
        p.pg.wait_for_function(
            "const i=document.querySelector('.camimg'); i && i.naturalWidth > 0",
            timeout=5000,
        )
        return
    _open_live(p, cls, preset)


@pytest.mark.parametrize("name,w,h,cls,preset", VIEWPORTS)
def test_workspace_viewports_live_camera_132(
        mk, monkeypatch, tmp_path, name, w, h, cls, preset):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _stub_16x9(p)
    _open_live_any(p, cls, preset)
    assert p.state()["cls"] == cls
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, f"camera132_{name}_on")


def test_live_camera_column_inline_flex_wins(mk, monkeypatch, tmp_path):
    """Splitter inline flex must beat the live-camera min-height rule."""
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1920, 1080).open()
    _stub_16x9(p)
    _open_live(p, "desktop", None)
    info = p.pg.evaluate("""() => {
      const el = document.querySelector(
        '.grp.col > div:has(> .pane[data-p=cam] .camwrap.live)');
      if (!el) return {ok:false, why:'no-slot'};
      el.style.flex = '0 0 400px';
      const cs = getComputedStyle(el);
      return {ok:true, basis: cs.flexBasis, height: el.getBoundingClientRect().height};
    }""")
    assert info["ok"], info
    assert info["basis"] == "400px", info
    assert info["height"] + 0.5 >= 390, info
    assert _no_overflow(p)
    assert p.errors == []


def test_desktop_score_keeps_class_agnostic_floor(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1920, 1080).open()
    _stub_16x9(p)
    _open_live(p, "desktop", None)
    info = p.pg.evaluate("""() => {
      const pane = document.querySelector('.pane[data-p=score]');
      if (!pane) return {ok:false};
      return {ok:true, h: pane.getBoundingClientRect().height};
    }""")
    assert info["ok"] and info["h"] + 0.5 >= 216, info
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, "camera132_desktop_score")


def test_one_light_theme_shot_132(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _stub_16x9(p)
    _open_live(p, "laptop", "everything")
    assert _inside(p, ".estop")
    assert _no_overflow(p)
    assert p.errors == []
    _shot(p, "camera132_light_laptop")

"""Issue #100 — Camera pane viewport check (headless; not a phone/desktop sign-off).

Viewports from the REQ: 360x800, 390x844, 768x1024, 1280x720, 1920x1080.
Also the AGENTS.md extras (320x537, 1024x768, 2560x1080). Dark screenshots
plus one light. Placeholder camera frame only — no real home images.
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
    ("phone360", 360, 800, "phone"),
    ("phone390", 390, 844, "phone"),
    ("tablet_portrait", 768, 1024, "tablet-portrait"),
    ("laptop", 1280, 720, "laptop"),
    ("desktop", 1920, 1080, "desktop"),
]
AGENTS_EXTRA = [
    ("s10e", 320, 537, "phone"),
    ("tablet_landscape", 1024, 768, "tablet-landscape"),
    ("ultrawide", 2560, 1080, "ultrawide"),
]
SHOTS = os.environ.get("REACHY_UI_SHOTS")


def _open_cam(p, cls):
    if cls == "phone":
        p.pg.click("[data-tab=more]")
        p.pg.click("[data-more=cam]")
    elif cls == "tablet-portrait":
        p.pg.click(".switcher [data-chip=cam]")
    elif cls == "tablet-landscape":
        p.pg.click(".rail [data-chip=cam]")
    elif cls == "laptop":
        if p.pg.locator("[data-p=cam]").count() == 0:
            p.pg.click(".dock [data-chip=cam]")
    p.pg.wait_for_selector("[data-testid=cam-dash]", state="attached")


def _open_ctl(p, cls):
    if cls == "phone":
        p.pg.click("[data-tab=ctl]")
    elif cls == "tablet-portrait":
        p.pg.click(".switcher [data-chip=ctl]")
    elif cls == "tablet-landscape":
        p.pg.click(".rail [data-chip=ctl]")
    elif cls == "laptop":
        p.pg.click(".dock [data-chip=ctl]")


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


@pytest.mark.parametrize("name,w,h,cls", VIEWPORTS + AGENTS_EXTRA)
def test_camera_dash_viewports(mk, monkeypatch, tmp_path, name, w, h, cls):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(w, h).open()
    _open_cam(p, cls)
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    dash = p.pg.inner_text("[data-testid=cam-dash]").upper()
    assert "PEEK" in dash and "GATE" in dash and "SLACK" in dash
    assert "UNIF" in dash
    assert "SLEEP PARKS MOTION" in dash
    assert p.pg.locator("[data-testid=cam-placeholder]").count() == 1
    assert p.pg.locator("[data-testid=cam-track]").count() == 1
    assert p.pg.locator(".camimg").count() == 0
    _open_ctl(p, cls)
    rest = p.pg.locator("[data-do='mode:rest']")
    assert rest.count() == 1
    assert rest.get_attribute("disabled") is not None
    assert _inside(p, ".estop")
    assert _inside(p, "[data-do='mode:rest']")
    assert _no_overflow(p)
    assert p.errors == []
    _open_cam(p, cls)
    if cls == "laptop":
        p.pg.keyboard.press("Alt+Shift+Digit3")
        p.pg.wait_for_function("WS.state().preset === 'operator'")
    _shot(p, f"camera_{name}")


def test_camera_dash_light_laptop(mk, monkeypatch, tmp_path):
    _seed_dash(monkeypatch, tmp_path)
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    _open_cam(p, "laptop")
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-peek]')")
    assert _no_overflow(p) and p.errors == []
    _shot(p, "camera_light_laptop")


def test_rest_posts_statue_rest_when_unlocked(mk, monkeypatch, tmp_path):
    g = Path(os.environ["REACHY_GUARDIAN_STATE_FILE"])
    snap = json.loads(g.read_text())
    snap["sleep_locked"] = False
    g.write_text(json.dumps(snap))
    p = mk(1920, 1080).open(expect="Sleep")
    p.pg.wait_for_function("!document.querySelector(\"[data-do='mode:rest']\").disabled")
    p.pg.click("[data-do='mode:rest']")
    p.pg.wait_for_timeout(300)
    paths = {path for _, path in p.posts}
    assert "statue_rest" in paths


def test_tracking_knobs_render_when_present(mk, monkeypatch):
    monkeypatch.setenv("REACHY_TRACK_FINE_BAND_DEG", "20")
    monkeypatch.setenv("REACHY_TRACK_TORSO_SHARE", "1")
    p = mk(1920, 1080).open()
    p.pg.wait_for_function("document.querySelector('[data-testid=cam-track]')")
    txt = p.pg.inner_text("[data-testid=cam-track]").upper()
    assert "TRACK" in txt and "FINE" in txt

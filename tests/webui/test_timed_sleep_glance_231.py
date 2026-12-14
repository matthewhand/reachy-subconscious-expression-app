"""Real browser coverage of confirmed timed sleep across Glance viewports."""
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.behaviours import timed_sleep
from tests.webui.test_workspace_ui_68 import (
    SHOTS, VIEWPORTS, _inside, _no_overflow, base_url, browser, mk,  # noqa: F401
)


@pytest.mark.parametrize("name,w,h,theme", [
    ("s10e", 320, 537, "dark"),
    *((n, w, h, "dark") for n, w, h, _ in VIEWPORTS),
    ("phone390", 390, 844, "light"),
])
def test_timed_sleep_countdown_and_controls(mk, monkeypatch, name, w, h, theme):
    clock = [100.0]
    monkeypatch.setattr(timed_sleep, "_clock", lambda: ("test-boot", clock[0], 1_800_000_000))
    assert timed_sleep.arm(14400)
    p = mk(w, h, theme)
    p.pg.goto(f"{p.base}/glance?theme={theme}", wait_until="domcontentloaded")

    modes = p.pg.locator("[data-glance-view=modes]")
    if modes.is_visible():
        modes.click()
    countdown = p.pg.get_by_test_id("timed-sleep-remaining")
    countdown.wait_for(state="visible")
    assert countdown.inner_text() == "Timed sleep · 4 h 0 min left"
    assert _no_overflow(p)
    assert _inside(p, "[data-testid=topbar-terminate-motors]")
    stop = p.pg.get_by_test_id("topbar-terminate-motors")
    stop.click(trial=True)
    if w <= 390:
        assert stop.bounding_box()["height"] >= 44

    if SHOTS:
        shots = Path(SHOTS)
        shots.mkdir(parents=True, exist_ok=True)
        p.pg.add_style_tag(content="img,canvas,video{visibility:hidden!important}")
        p.pg.screenshot(path=shots / f"timed-sleep-{name}-{theme}.png")
    if theme == "light":
        clock[0] += 14400
        countdown.wait_for(state="hidden")
    assert p.posts == []
    assert p.errors == []

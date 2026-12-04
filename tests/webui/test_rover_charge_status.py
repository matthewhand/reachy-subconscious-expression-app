"""Cable state is a read-only Inspector tile, including on the smallest phone."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from tests.webui.test_workspace_ui_68 import (  # noqa: E402,F401
    SHOTS, base_url, browser, mk, _inside, _mask_camera, _no_overflow,
)

SIZES = [(320, 537), (360, 800), (390, 844), (768, 1024),
         (1024, 768), (1280, 720), (1920, 1080), (2560, 1080)]


@pytest.mark.parametrize(("width", "height", "theme"),
                         [(w, h, "dark") for w, h in SIZES] + [(1280, 720, "light")])
def test_charge_status_layout_and_no_write(mk, monkeypatch, width, height, theme):  # noqa: F811
    from reachy_subconscious_expression_app.core import live_contracts

    monkeypatch.setenv("UGV_ESP32_CHARGE_MONITOR", "1")
    fixture = {"state": "unavailable"}
    monkeypatch.setattr(live_contracts, "read_rover_charge_status", lambda: fixture["state"])
    p = mk(width, height, theme)
    p.open()
    if width < 700:
        p.pg.locator("[data-tab=state]").click()
    elif width < 1000:
        p.pg.locator(".switcher [data-chip=state]").click()
    elif width < 1100 and not p.pg.locator("[data-p=state]").count():
        p.pg.locator(".rail [data-chip=state]").click()
    p.pg.get_by_text("Rover charging interlock").wait_for()
    p.pg.get_by_text("Cable status unavailable · Motion locked").wait_for()
    fixture["state"] = "connected"
    p.pg.get_by_text("Cable connected · Motion locked").wait_for()
    assert _no_overflow(p)
    assert _inside(p, ".estop")
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(path=str(Path(SHOTS) / f"charge-{width}-{height}-{theme}.png"))
    assert not p.posts
    assert not p.errors

def test_disconnected_state_expires_on_loss_of_status(mk, monkeypatch):  # noqa: F811
    from reachy_subconscious_expression_app.core import live_contracts

    monkeypatch.setenv("UGV_ESP32_CHARGE_MONITOR", "1")
    monkeypatch.setattr(live_contracts, "read_rover_charge_status", lambda: "disconnected")
    p = mk(1280, 720).open()
    p.pg.get_by_text("Cable disconnected · Charging interlock clear").wait_for()
    p.ctx.route("**/state", lambda route: route.abort())
    p.pg.get_by_text("Cable status unavailable · Motion locked").wait_for(timeout=6000)
    assert not p.posts


def test_rover_costume_selection_stays_local_during_state_refresh(mk, monkeypatch):  # noqa: F811
    from reachy_subconscious_expression_app.core import live_contracts

    monkeypatch.setenv("UGV_ESP32_CHARGE_MONITOR", "1")
    fixture = {"state": "unavailable"}
    monkeypatch.setattr(live_contracts, "read_rover_charge_status", lambda: fixture["state"])
    p = mk(320, 537, "dark").open()
    p.pg.locator("[data-tab=state]").click()
    picker = p.pg.get_by_role("combobox", name="Rover 6WD costume")
    picker.wait_for()
    assert picker.bounding_box()["height"] >= 44
    p.pg.get_by_text("Link unverified").wait_for()
    picker.select_option("night-interceptor")
    fixture["state"] = "connected"
    p.pg.get_by_text("Telemetry available").wait_for()
    assert picker.input_value() == "night-interceptor"
    p.pg.reload()
    if not picker.is_visible():
        p.pg.locator("[data-tab=state]").click()
    picker.wait_for()
    assert picker.input_value() == "night-interceptor"
    assert _no_overflow(p)
    assert not p.posts
    assert not p.errors

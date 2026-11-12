"""The density toggle, notifications and Diary are accessible in the shared header."""

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import expect  # noqa: E402
from reachy_subconscious_expression_app.webui import demo  # noqa: E402
from tests.webui import test_settings_touch as touch  # noqa: E402
from tests.webui.test_glance_phone import glance_server, open_glance  # noqa: E402,F401
from tests.webui.test_settings_touch import browser, settings_browser  # noqa: E402,F401


@pytest.mark.parametrize("width,height", [(320, 537), (390, 844), (768, 1024), (1920, 1080)])
def test_density_notification_badge_and_diary(settings_browser, monkeypatch, width, height):
    monkeypatch.setattr(touch, "PAGES", (*touch.PAGES, "/diary"))
    page, errors, writes = settings_browser("/settings", width, height, pending=2)
    toggle = page.get_by_test_id("ui-density-simple")
    bell = page.get_by_test_id("topbar-notifications")
    diary = page.get_by_test_id("topbar-diary")
    for density, label in [("simple", "Simple"), ("operate", "Full")]:
        expect(page.locator("html")).to_have_attribute("data-ui-density", density)
        expect(toggle).to_have_text(label)
        other = "Full" if density == "simple" else "Simple"
        expect(toggle).to_have_accessible_name(f"{label} view. Switch to {other}.")
        expect(bell.locator(".notif-badge")).to_have_text("2")
        expect(bell.locator(".notif-badge")).to_be_visible()
        expect(diary).to_be_visible()
        expect(page.get_by_test_id("topbar-terminate-motors")).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if density == "operate":
            bell.click(timeout=5000)
            expect(page.get_by_test_id("topbar-notif-modal")).to_be_visible()
            page.get_by_test_id("topbar-notif-close").click()
        toggle.click(timeout=5000)
    expect(toggle).to_have_text("Simple")

    # Reach Diary in Simple through its header link, with the layout preference retained.
    diary.click()
    expect(page).to_have_url("http://127.0.0.1:18767/diary")
    expect(page.locator("html")).to_have_attribute("data-ui-density", "simple")
    expect(diary).to_have_attribute("aria-current", "page")
    assert not errors and not writes


def test_demo_diary_has_isolated_empty_feeds():
    client = TestClient(demo.create_app())
    assert client.get("/diary").status_code == 200
    assert client.get("/diary/data").json() == {"count": 0, "entries": []}
    assert client.get("/diary/summary").json() == {"rows": []}



@pytest.mark.parametrize("stage", ["kiosk", "cockpit", "faceplate"])
def test_glance_badge_and_estop_at_each_stage(open_glance, monkeypatch, stage):
    original_state = demo.DemoRobot.state
    monkeypatch.setattr(demo.DemoRobot, "state", lambda self: {
        **original_state(self), "queue": {"pending": 2, "urgent_pending": 0},
    })
    page, _, _, writes, outside, errors = open_glance(390, 844)
    origin = page.url.split("/glance", 1)[0]
    page.goto(f"{origin}/glance?stage={stage}")
    bell = page.get_by_test_id("topbar-notifications")
    expect(bell.locator(".notif-badge")).to_have_text("2")
    expect(page.locator("html")).to_have_attribute("data-stage", stage)
    expect(page.get_by_test_id("topbar-diary")).to_be_in_viewport()
    expect(page.get_by_test_id("topbar-terminate-motors")).to_be_in_viewport()
    assert not writes and not outside and not errors

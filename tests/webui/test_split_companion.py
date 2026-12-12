"""Synthetic Companion controls using the shared offline Playwright harness."""
from urllib.parse import parse_qs

import pytest

from tests.webui import test_split_browser as harness

browser = harness.browser
session = harness.session


def control(page, name):
    return page.locator(f'[data-cp-action="{name}"]')


def idle(client):
    client.state["guardian"]["state"] = "IDLE"
    client.state["conscious"]["alive"] = False


def confirm(page):
    page.locator(".cp-confirm .primary").click()


def test_start_call_is_deliberate(session):
    idle(session)
    session.open("/companion")
    page = session.page
    page.locator('.cp-rooms a[href="/companion/talk"]').click()
    control(page, "call").click()
    assert page.locator("#estop").is_enabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    assert not session.writes
    control(page, "call").click()
    with page.expect_response("**/wake") as result:
        confirm(page)
    assert parse_qs(result.value.request.post_data) == {
        "conversation": ["true"], "reason": ["companion"], "pad_view": ["chat"],
    }
    assert session.writes == [("POST", "/wake")]


@pytest.mark.parametrize("session", [(320, 537)], indirect=True)
def test_quiet_then_resume(session):
    session.open("/companion")
    page = session.page
    with page.expect_response("**/notify/quiet") as result:
        control(page, "quiet").tap()
    assert result.value.request.post_data_json == {"seconds": 1800}
    page.wait_for_selector("#notice:not([hidden])")
    session.state["quiet_mode"] = {"active": True, "seconds_remaining": 1740}
    session.push()
    control(page, "resume").tap()
    assert session.writes == [("POST", "/notify/quiet")]
    with page.expect_response("**/notify/quiet"):
        confirm(page)
    assert session.writes[-1] == ("DELETE", "/notify/quiet")


@pytest.mark.parametrize("mode,path", [("sleep", "/sleep"), ("nap", "/sleep/timed")])
def test_sleep_confirm(session, mode, path):
    idle(session)
    session.open("/companion/rest")
    page = session.page
    control(page, mode).click()
    assert not session.writes
    with page.expect_response("**" + path) as result:
        confirm(page)
    if mode == "nap":
        assert result.value.request.post_data_json == {"duration_s": 1800}
    assert session.writes == [("POST", path)]


@pytest.mark.parametrize("room,command", [("talk", "call"), ("watch", "guard"),
                                         ("direct", "animated"), ("rest", "sleep")])
def test_offline_revokes_confirmation(session, room, command):
    idle(session)
    session.open("/companion/" + room)
    page = session.page
    control(page, command).click()
    assert page.locator(".cp-confirm").is_visible()
    if command == "animated":
        assert "0%" in page.locator(".cp-confirm").inner_text()
    session.state["guardian"]["online"] = False
    session.push()
    page.wait_for_selector(".cp-confirm", state="detached")
    assert control(page, command).is_disabled()
    assert page.locator("#estop").is_enabled()
    assert not session.writes


def test_estop_disarms_listen(session):
    idle(session)
    session.page.route("**/listening", lambda route: route.fulfill(json={"enabled": False}))
    session.open("/companion/rest")
    page = session.page
    control(page, "listen").click()
    session.state["guardian"]["motor_estop"] = True
    session.push()
    page.wait_for_selector(".cp-confirm", state="detached")
    assert control(page, "listen").is_disabled()
    assert "E-stop" in page.locator('[data-cp-field="armed"]').inner_text()
    assert not session.writes


def test_night_volume(session):
    session.open("/companion/routines")
    page = session.page
    page.locator('[name="start"]').fill("22:30")
    page.locator('[name="end"]').fill("07:00")
    page.locator('[name="sunday_end"]').fill("06:30")
    save = page.get_by_role("button", name="Save schedule")
    save.click()
    page.wait_for_selector('#notice[data-kind="error"]')
    assert not session.writes
    page.locator('[name="sunday_end"]').fill("08:30")
    with page.expect_response("**/night_volume") as result:
        save.click()
    body = result.value.request.post_data_json
    assert (body["start"], body["end"], body["sunday_end"]) == ("22:30", "07:00", "08:30")
    assert session.writes == [("POST", "/night_volume")]


def test_volume_requires_apply(session):
    session.open("/companion/talk")
    page = session.page
    slider = page.locator("#cp-level:enabled")
    slider.press("Home")
    slider.press("ArrowRight")
    assert not session.writes
    with page.expect_response(lambda r: r.url.endswith("/audio/volume") and r.request.method == "POST") as result:
        control(page, "volume").click()
    assert result.value.request.post_data_json == {"volume_pct": 1}
    assert session.writes == [("POST", "/audio/volume")]

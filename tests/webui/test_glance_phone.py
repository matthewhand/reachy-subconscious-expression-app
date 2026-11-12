"""Exercise Glance in Chromium with a synthetic camera and no live requests."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import expect  # noqa: E402
from reachy_subconscious_expression_app.webui import demo  # noqa: E402
from tests.webui.test_workspace_ui_68 import SHOTS, VIEWPORTS, browser  # noqa: E402,F401


JPEG = "/camera/latest.jpg"


@pytest.fixture(scope="module")
def glance_server():
    from uvicorn import Config, Server

    app = demo.create_app()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = Server(Config(app, log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.025)
            else:
                pytest.fail("Mock Glance server did not start")
            yield origin, TestClient(app)
        finally:
            server.should_exit = True
            worker.join(timeout=5)


@pytest.fixture
def open_glance(browser, glance_server):
    origin, client = glance_server
    contexts = []

    def open_at(width, height, theme="dark", focus=None):
        assert client.post("/camera/stream", json={"enabled": True}).json()["demo"]
        context = browser.new_context(
            viewport={"width": width, "height": height},
            has_touch=width <= 700, is_mobile=width <= 700, color_scheme=theme,
        )
        contexts.append(context)
        if focus:
            context.add_init_script(
                f"localStorage.setItem('reachy-overlay-focus', {json.dumps(focus)});"
                "localStorage.setItem('reachy-main-view', 'avatar');"
            )
        page = context.new_page()
        camera = {"ready": True, "stale": False, "corrupt": False}
        writes, outside, errors = [], [], []

        def handle(route):
            url = urlsplit(route.request.url)
            if f"{url.scheme}://{url.netloc}" != origin:
                outside.append(route.request.url)
                route.abort()
                return
            if route.request.method != "GET":
                writes.append((route.request.method, url.path))
                route.fulfill(status=405, json={"ok": False})
                return
            if url.path == "/camera/latest":
                route.fulfill(json={"ok": camera["ready"], "stale": camera["stale"], "url": JPEG})
                return
            if url.path == JPEG and camera["corrupt"]:
                route.fulfill(content_type="image/jpeg", body=b"bad test frame")
                return
            if url.path == "/glance":
                # Exercise live-layout CSS and JS while keeping the entire backend synthetic.
                response = route.fetch()
                body = response.body().replace(b' data-demo="on"', b"", 1)
                route.fulfill(response=response, body=body)
                return
            route.continue_()

        context.route("**/*", handle)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.goto(f"{origin}/glance?theme={theme}", wait_until="domcontentloaded")
        page.wait_for_function(
            "Boolean(window.__lastWsState?.guardian && window.reachyApplyCameraStream)", timeout=7000,
        )
        return page, context, camera, writes, outside, errors

    yield open_at
    for context in contexts:
        context.close()


def _nav(page, name):
    return page.get_by_test_id("glance-phone-views").get_by_role("button", name=name, exact=True)


def _reach_modes(page):
    _nav(page, "Modes").click()
    expect(_nav(page, "Modes")).to_have_attribute("aria-current", "true")
    card = page.get_by_test_id("mode-card")
    for label in ("Sleep", "Statue", "Animated", "Chat", "Guard"):
        button = card.get_by_role("button", name=label, exact=True)
        button.click(trial=True, timeout=5000)
        box = button.bounding_box()
        assert box is not None and box["width"] >= 44 and box["height"] >= 52


@pytest.mark.parametrize("name,width,height,theme", [
    ("s10e", 320, 537, "dark"),
    *((n, w, h, "dark") for n, w, h, _ in VIEWPORTS),
    ("phone390", 390, 844, "light"),
])
def test_glance_viewports(open_glance, name, width, height, theme):
    page, _, _, writes, outside, errors = open_glance(width, height, theme)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    estop = page.get_by_test_id("topbar-terminate-motors").bounding_box()
    assert estop is not None and min(estop["x"], estop["y"]) >= 0
    assert estop["x"] + estop["width"] <= width and estop["y"] + estop["height"] <= height
    if width <= 700:
        assert estop["width"] >= 44 and estop["height"] >= 44
        _reach_modes(page)
        _nav(page, "Audio").click()
        expect(_nav(page, "Audio")).to_have_attribute("aria-current", "true")
        _nav(page, "Cam").click()
        expect(_nav(page, "Cam")).to_have_attribute("aria-current", "true")
    else:
        expect(page.get_by_test_id("glance-phone-views")).to_be_hidden()
        page.get_by_test_id("mode-card").get_by_role("button", name="Sleep", exact=True).click(trial=True)
    if SHOTS:
        path = Path(SHOTS)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path / f"glance-{name}-{theme}.png",
                        mask=[page.get_by_test_id("glance-camera")])
    assert not writes and not outside and not errors


def test_phone_modes_survive_persisted_puppet_overlay(open_glance):
    page, _, _, writes, outside, errors = open_glance(390, 844, focus="puppet")
    expect(page.get_by_test_id("glance-camera")).to_be_visible()
    assert page.evaluate("localStorage.getItem('reachy-main-view')") == "avatar"
    _reach_modes(page)
    assert not writes and not outside and not errors


def test_tablet_keeps_explicit_puppet_overlay(open_glance):
    page, _, _, writes, outside, errors = open_glance(768, 1024, focus="puppet")
    expect(page.get_by_test_id("mode-card")).to_be_hidden()
    page.get_by_test_id("pane-toggle-puppet").click()
    expect(page.get_by_test_id("mode-card")).to_be_visible()
    assert not writes and not outside and not errors


def test_phone_glance_swipes_with_touch(open_glance):
    page, context, _, writes, outside, errors = open_glance(390, 844)
    scroller = page.get_by_test_id("glance-mode")
    scroller.scroll_into_view_if_needed()
    box = scroller.bounding_box()
    assert box is not None
    y = round(box["y"] + min(115, box["height"] / 2))
    session = context.new_cdp_session(page)

    def swipe_left():
        x0, x1 = 350, 38
        session.send("Input.dispatchTouchEvent", {
            "type": "touchStart", "touchPoints": [{"x": x0, "y": y}],
        })
        for step in range(1, 9):
            session.send("Input.dispatchTouchEvent", {
                "type": "touchMove", "touchPoints": [{"x": x0 + (x1 - x0) * step / 8, "y": y}],
            })
            page.wait_for_timeout(17)
        session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

    swipe_left()
    expect(_nav(page, "Modes")).to_have_attribute("aria-current", "true")
    swipe_left()
    expect(_nav(page, "Audio")).to_have_attribute("aria-current", "true")
    assert not writes and not outside and not errors


def test_camera_distinguishes_missing_corrupt_stale_and_disabled_frames(open_glance, glance_server):
    page, _, camera, writes, outside, errors = open_glance(390, 844)
    status = page.get_by_test_id("glance-camera-status")
    poster = page.get_by_test_id("glance-stage-poster")
    page.wait_for_function("document.getElementById('reachy-stage-poster').naturalWidth > 0")
    expect(status).to_be_hidden()

    camera.update(ready=False)
    page.evaluate("window.reachyApplyCameraStream()")
    expect(status).to_have_text("Waiting for a camera frame…")
    expect(poster).to_be_hidden()

    camera.update(ready=True, stale=True)
    page.evaluate("window.reachyApplyCameraStream()")
    expect(status).to_be_visible()
    expect(poster).to_be_hidden()

    camera.update(stale=False, corrupt=True)
    page.evaluate("""() => {
        window.glanceBadFrame = false;
        document.getElementById('reachy-stage-poster').addEventListener(
            'error', () => { window.glanceBadFrame = true; }, {once: true}
        );
        window.reachyApplyCameraStream();
    }""")
    page.wait_for_function("window.glanceBadFrame")
    expect(status).to_be_visible()
    expect(poster).to_be_hidden()

    camera.update(corrupt=False)
    # The automatic refresh should recover without an explicit capture.
    expect(status).to_be_hidden(timeout=6500)
    page.wait_for_function("document.getElementById('reachy-stage-poster').naturalWidth > 0")

    _, client = glance_server
    assert client.post("/camera/stream", json={"enabled": False}).json()["demo"]
    page.evaluate("window.reachyHud.loadCameraStream()")
    expect(status).to_have_text("Stream off")
    expect(poster).to_be_hidden()
    assert not writes and not outside and not errors

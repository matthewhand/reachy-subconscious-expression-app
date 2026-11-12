"""Run Lab JavaScript against the real route contracts with fake side effects."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import expect  # noqa: E402
from reachy_subconscious_expression_app.core import live_contracts  # noqa: E402
from reachy_subconscious_expression_app.expression import primitives  # noqa: E402
from reachy_subconscious_expression_app.webui import server  # noqa: E402
from reachy_subconscious_expression_app.webui.routers import express  # noqa: E402
from tests.webui.test_workspace_ui_68 import SHOTS, VIEWPORTS, browser  # noqa: E402,F401


ORIGIN = "http://127.0.0.1:18766"
WRITE_CONTRACTS = {
    ("POST", "/sleep"), ("POST", "/wake"), ("POST", "/guard/enter"),
    ("POST", "/guard/exit"), ("POST", "/control/terminate_motors"),
    ("POST", "/control/enable_motors"), ("POST", "/express/emotion/curious1"),
    ("PUT", "/config/autosleep"), ("POST", "/night_volume"),
}


@pytest.fixture
def lab_browser(browser, monkeypatch):
    writes, commands, motions, external, errors = [], [], [], [], []
    monkeypatch.setenv("REACHY_AUTH_MODE", "off")
    def record_command(verb, arg=None):
        commands.append((verb, arg))
        return True

    monkeypatch.setattr(live_contracts, "write_guardian_request", record_command)
    monkeypatch.setattr(primitives, "default_registry", lambda: SimpleNamespace(
        dances=lambda: (), emotions=lambda: ("curious1",),
    ))

    def record_motion(desire):
        motions.extend(desire.primitives)
        return JSONResponse({"ok": True, "primitives": desire.primitives})

    monkeypatch.setattr(express, "_enqueue", record_motion)
    client = TestClient(server.app)
    contexts = []

    def open_page(path, width=1280, height=720, theme="dark"):
        context = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
        contexts.append(context)
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        def intercept(route):
            req = route.request
            u = urlsplit(req.url)
            if f"{u.scheme}://{u.netloc}" != ORIGIN:
                external.append(req.url)
                route.abort()
                return
            if req.method != "GET":
                writes.append((req.method, u.path, req.post_data or ""))
                if (req.method, u.path) not in WRITE_CONTRACTS:
                    route.fulfill(status=405, json={"ok": False})
                    return
                response = client.request(
                    req.method, u.path, content=req.post_data or "",
                    headers={"content-type": req.headers.get("content-type", "")},
                )
            elif u.path == "/state":
                route.fulfill(json={"guardian": {"state": "IDLE", "motor_estop": False}})
                return
            elif u.path == "/audio/volume":
                route.fulfill(json={"volume_pct": 35})
                return
            elif u.path == "/wake_words/armed":
                route.fulfill(json={"available": ["okay_nabu"], "armed": ["okay_nabu"]})
                return
            elif u.path in ("/primitives", "/primitives/by_mood/curious"):
                entry = {"name": "curious1", "kind": "emotion", "mood_category": "curious"}
                route.fulfill(json={"dances": [], "emotions": [entry], "primitives": [entry]})
                return
            elif u.path.startswith("/primitives/by_mood/"):
                route.fulfill(json={"primitives": []})
                return
            else:
                response = client.get(u.path + (f"?{u.query}" if u.query else ""))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        context.route("**/*", intercept)
        page.goto(ORIGIN + path, wait_until="networkidle")
        assert not writes and not external
        return page

    yield SimpleNamespace(open=open_page, writes=writes, commands=commands, motions=motions, errors=errors)
    for context in contexts:
        context.close()


def _confirm(page, button, path, *, accept):
    seen = []

    def dialog(value):
        seen.append(value.message)
        if accept:
            value.accept()
        else:
            value.dismiss()

    page.once("dialog", dialog)
    if accept:
        with page.expect_response(lambda r: urlsplit(r.url).path == path and r.request.method != "GET") as response:
            button.click()
        assert response.value.ok, response.value.text()
    else:
        button.click()
    assert seen and "live robot" in seen[0]


def test_deck_lifecycle_and_stop_require_confirmation(lab_browser):
    lab = lab_browser
    page = lab.open("/lab/deck")
    expect(page.get_by_test_id("lab-deck-live")).to_have_text("live")
    for testid, path in (
        ("lab-deck-mode-sleep", "/sleep"), ("lab-deck-mode-active", "/wake"),
        ("lab-deck-mode-guard", "/guard/enter"), ("lab-deck-guard-arm", "/guard/exit"),
        ("lab-deck-estop", "/control/terminate_motors"), ("lab-deck-estop", "/control/enable_motors"),
        ("lab-estop", "/control/terminate_motors"),
    ):
        control = page.get_by_test_id(testid)
        before = len(lab.writes)
        _confirm(page, control, path, accept=False)
        assert len(lab.writes) == before
        _confirm(page, control, path, accept=True)
        assert len(lab.writes) == before + 1
    wake = next(data for method, path, data in lab.writes if path == "/wake")
    assert parse_qs(wake) == {"reason": ["lab-deck"], "conversation": ["false"], "pad_view": ["statue"]}
    assert (live_contracts.VERB_WAKE, "statue") in lab.commands
    assert (live_contracts.VERB_ENABLE_MOTORS, None) in lab.commands
    assert not lab.errors


def test_moodpad_sends_selected_primitive_to_express(lab_browser):
    lab = lab_browser
    page = lab.open("/lab/moodpad")
    page.get_by_test_id("lab-moodpad-primitives").get_by_role("button", name="curious1").click()
    with page.expect_response("**/express/emotion/curious1") as response:
        page.get_by_test_id("lab-moodpad-play-robot").click()
    assert response.value.ok
    assert lab.motions == ["curious1"]
    expect(page.get_by_test_id("lab-moodpad-live-status")).to_contain_text("queued")
    assert not lab.errors


def test_copilot_apply_sends_the_current_registry_shape(lab_browser):
    lab = lab_browser
    page = lab.open("/lab/copilot")
    page.get_by_test_id("lab-copilot-input").fill("Set auto-sleep after 5 minutes")
    page.get_by_test_id("lab-copilot-send").click()
    apply = page.locator('[data-testid^="lab-copilot-apply-"]').first
    with page.expect_response("**/config/autosleep") as response:
        apply.click()
    assert response.value.ok, response.value.text()
    assert len(lab.writes) == 1
    method, path, data = lab.writes[0]
    assert (method, path, json.loads(data)) == ("PUT", "/config/autosleep", {"idle_s": 300})
    assert not lab.errors


@pytest.mark.parametrize("name,width,height,theme", [
    ("s10e", 320, 537, "dark"),
    *((n, w, h, "dark") for n, w, h, _ in VIEWPORTS),
    ("phone390", 390, 844, "light"),
])
def test_lab_viewports(lab_browser, name, width, height, theme):
    lab = lab_browser
    for path in ("/lab", "/lab/deck", "/lab/moodpad", "/lab/rhythm", "/lab/copilot"):
        page = lab.open(path, width, height, theme)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), path
        stop = page.get_by_test_id("lab-estop").bounding_box()
        assert stop is not None and min(stop["x"], stop["y"]) >= 0, path
        assert stop["x"] + stop["width"] <= width and stop["y"] + stop["height"] <= height, path
        if width <= 390:
            assert stop["width"] >= 44 and stop["height"] >= 44, path
        if path == "/lab/deck":
            page.get_by_test_id("lab-deck-mode-sleep").click(trial=True)
        if SHOTS:
            shots = Path(SHOTS)
            shots.mkdir(parents=True, exist_ok=True)
            slug = path.strip("/").replace("/", "-")
            page.screenshot(path=shots / f"{slug}-{name}-{theme}.png")
        assert not lab.errors, (path, lab.errors)
        page.context.close()

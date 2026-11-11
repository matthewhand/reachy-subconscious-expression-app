"""Issue #68 — /workspace in a real headless browser.

Standard (also in AGENTS.md): viewports 360x800 and 390x844 (phone), 768x1024
(tablet portrait), 1024x768 (tablet landscape), 1280x720 (laptop, tightest),
1920x1080 (desktop) and 2560x1080 (ultrawide). Each must show the right layout
class, have no horizontal overflow, no console errors, E-STOP on screen, and
the main controls reachable. Set REACHY_UI_SHOTS=<dir> to also write dark
screenshots (plus one light) with the camera area masked.

Needs playwright + a chromium build; skips cleanly without them. Every
non-GET request the page makes is answered by the test, so nothing here can
reach a guardian or move a motor.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.webui import server  # noqa: E402

VIEWPORTS = [
    ("phone360", 360, 800, "phone"),
    ("phone390", 390, 844, "phone"),
    ("tablet_portrait", 768, 1024, "tablet-portrait"),
    ("tablet_landscape", 1024, 768, "tablet-landscape"),
    ("laptop", 1280, 720, "laptop"),
    ("desktop", 1920, 1080, "desktop"),
    ("ultrawide", 2560, 1080, "ultrawide"),
]
SHOTS = os.environ.get("REACHY_UI_SHOTS")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def base_url(monkeypatch, tmp_path):
    # Function scoped on purpose: the root conftest re-points every state-file
    # env var per test, so the seed has to be applied after it.
    from uvicorn import Config, Server

    tmp = tmp_path
    mp = monkeypatch
    now = time.time()
    files = {
        "REACHY_GUARDIAN_STATE_FILE": "g.json",
        "REACHY_GUARDIAN_REQUEST_FILE": "req.txt",
        "REACHY_WAKE_EVENT_HISTORY_FILE": "wake.jsonl",
        "REACHY_GUARDIAN_STATE_HISTORY_FILE": "gs.jsonl",
        "REACHY_TRANSCRIPT_FILE": "tr.jsonl",
        "REACHY_ACTIVITY_DIARY_FILE": "diary.jsonl",
        "REACHY_AMBIENT_NOISE_HISTORY_FILE": "amb.json",
        "REACHY_AMBIENT_NOISE_FILE": "amb-now.json",
        "REACHY_NOTIFICATIONS_FILE": "n.json",
        "REACHY_AUTO_QUIET_HISTORY_FILE": "aq.jsonl",
    }
    for env, name in files.items():
        mp.setenv(env, str(tmp / name))
    mp.setenv("XDG_STATE_HOME", str(tmp / "xdg"))
    (tmp / "g.json").write_text(json.dumps({
        "online": True, "pid": 1, "state": "SLEEPING", "wake_word_armed": True,
        "guard_mode_engaged": False, "sleep_locked": True, "motor_estop": False,
        "updated_at": now}))
    from reachy_subconscious_expression_app.core import live_contracts
    mp.setattr(live_contracts, "guardian_state_liveness", lambda snap, **kw: "online")  # no heartbeat thread in tests
    rows = lambda *r: "".join(json.dumps(x) + "\n" for x in r)  # noqa: E731
    (tmp / "wake.jsonl").write_text(rows({"ts": now - 40, "model": "okay_nabu", "score": .9, "state": "SLEEPING"}))
    (tmp / "gs.jsonl").write_text(rows({"ts": now - 39, "from": "SLEEPING", "to": "IDLE", "reason": "wake"}))
    (tmp / "diary.jsonl").write_text(rows({"ts": now - 30, "primitive": "wave_back", "kind": "emotion"}))
    (tmp / "tr.jsonl").write_text(rows(
        {"ts": now - 35, "role": "user", "text": "hello reachy", "intent": "greeting", "primitives": ["nod"]},
        {"ts": now - 33, "role": "assistant", "text": "Hi! What can I do?"},
        {"ts": now - 20, "role": "user", "text": "<img src=x onerror=alert(1)>"}))
    port = _free_port()
    srv = Server(Config(app=server.app, host="127.0.0.1", port=port, log_level="warning", loop="asyncio"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError("server did not start")
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(timeout=3)


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no chromium: {e}")
        yield b
        b.close()


class Page:
    def __init__(self, browser, base, w, h, theme="dark"):
        self.ctx = browser.new_context(viewport={"width": w, "height": h})
        self.posts: list[tuple[str, str]] = []
        self.errors: list[str] = []

        def route(r):
            req = r.request
            if req.method != "GET":
                self.posts.append((req.method, req.url.split("?")[0].split("/", 3)[-1]))
                r.fulfill(status=200, content_type="application/json", body='{"ok":true}')
            else:
                r.continue_()

        self.ctx.route("**/*", route)
        self.pg = self.ctx.new_page()
        self.pg.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.pg.on("pageerror", lambda e: self.errors.append(str(e)))
        self.base, self.theme = base, theme

    def open(self, qs="", expect="Sleep"):
        self.pg.goto(f"{self.base}/workspace?theme={self.theme}{qs}", wait_until="domcontentloaded")
        self.pg.wait_for_function("window.WS && document.querySelector('.estop')")
        try:
            self.pg.wait_for_function("document.querySelector('[data-live=status]').textContent.includes('" + expect + "')",
                                      timeout=8000)
        except Exception:
            dbg = self.pg.evaluate("""async () => [document.querySelector('[data-live=status]').textContent,
              JSON.stringify((await (await fetch('/state')).json()).guardian)]""")
            raise AssertionError(f"status never showed Sleep: {dbg} errors={self.errors}")
        return self

    def state(self):
        return self.pg.evaluate("WS.state()")

    def close(self):
        self.ctx.close()


@pytest.fixture
def mk(browser, base_url):
    made = []

    def _mk(w, h, theme="dark"):
        p = Page(browser, base_url, w, h, theme)
        made.append(p)
        return p

    yield _mk
    for p in made:
        p.close()


def _no_overflow(p):
    return p.pg.evaluate("document.documentElement.scrollWidth <= innerWidth && document.body.scrollWidth <= innerWidth")


def _inside(p, sel):
    return p.pg.evaluate("""(sel) => { const e=document.querySelector(sel); if(!e) return false;
      const r=e.getBoundingClientRect(); return r.width>0 && r.height>0 && r.left>=0 && r.right<=innerWidth+0.5 && r.top>=0 && r.bottom<=innerHeight+0.5; }""", sel)


def _mask_camera(p):
    p.pg.add_style_tag(content=".camslot,.camimg{visibility:hidden!important}.camwrap{background:#111!important}")


@pytest.mark.parametrize("name,w,h,cls", VIEWPORTS)
def test_layout_class_overflow_errors_and_reachability(mk, name, w, h, cls):
    p = mk(w, h).open()
    p.pg.wait_for_timeout(600)
    assert p.state()["cls"] == cls
    assert _no_overflow(p), f"horizontal overflow at {w}x{h}"
    assert _inside(p, ".estop"), "E-STOP must always be on screen in the header"
    if cls == "phone":
        assert _inside(p, ".tabbar")
        p.pg.click("[data-tab=ctl]")
        assert _inside(p, "[data-do='mode:sleep']") and _inside(p, "[data-do='head:reset']")
        p.pg.click("[data-tab=more]")
        assert _inside(p, "[data-more=cam]")
    elif cls == "tablet-portrait":
        assert _inside(p, ".switcher")
        p.pg.click(".switcher [data-chip=ctl]")
        assert _inside(p, "[data-do='mode:sleep']")
    elif cls == "tablet-landscape":
        p.pg.click(".rail [data-chip=ctl]")
        assert _inside(p, "[data-do='mode:sleep']")
    elif cls == "laptop":
        assert set(p.state()["vis"]) == {"talk", "state", "cam", "score"}
        p.pg.click(".dock [data-chip=ctl]")
        assert _inside(p, "[data-do='mode:sleep']")
    else:
        assert set(p.state()["vis"]) == {"talk", "state", "score", "cam", "ctl", "face", "lab"}
        for sel in ("[data-do='mode:sleep']", "[data-do='head:reset']", ".composer"):
            assert _inside(p, sel), sel
    assert _no_overflow(p)
    assert p.errors == []
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(path=str(Path(SHOTS) / f"workspace_{name}.png"))


def test_one_light_theme_screenshot_and_no_overflow(mk):
    p = mk(1280, 720, "light").open()
    assert p.pg.evaluate("document.documentElement.dataset.theme") == "light"
    assert _no_overflow(p) and p.errors == []
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        _mask_camera(p)
        p.pg.screenshot(path=str(Path(SHOTS) / "workspace_light_laptop.png"))


@pytest.mark.parametrize("w,h,cls", [(699, 900, "phone"), (700, 1000, "tablet-portrait"), (1000, 700, "tablet-landscape"),
                                     (1099, 700, "tablet-landscape"), (1100, 700, "laptop"), (1499, 800, "laptop"),
                                     (1500, 900, "desktop"), (2199, 900, "desktop"), (2200, 900, "ultrawide")])
def test_breakpoints(mk, w, h, cls):
    p = mk(1280, 720).open()
    assert p.pg.evaluate("([w,h]) => WS.detectCls(w,h)", [w, h]) == cls


def test_resize_across_breakpoint_loads_that_classes_layout(mk):
    p = mk(1920, 1080).open()
    p.pg.keyboard.press("Alt+Shift+Digit2")                 # Talk preset on desktop
    assert p.state()["preset"] == "talk"
    p.pg.set_viewport_size({"width": 390, "height": 844})
    p.pg.wait_for_function("WS.state().cls === 'phone'")
    assert p.state()["preset"] == "everything"              # phone has its own record
    p.pg.set_viewport_size({"width": 1920, "height": 1080})
    p.pg.wait_for_function("WS.state().cls === 'desktop'")
    assert p.state()["preset"] == "talk"                    # desktop remembered


def test_presets_persist_per_device_class_across_reload(mk):
    p = mk(1920, 1080).open()
    assert p.state()["preset"] == "everything"
    p.pg.keyboard.press("Alt+Shift+Digit1")
    assert p.state()["preset"] == "focus" and set(p.state()["vis"]) == {"talk", "score"}
    saved = json.loads(p.pg.evaluate("localStorage.getItem('reachy.ws.v1.desktop')"))
    assert saved["preset"] == "focus"
    assert p.pg.evaluate("localStorage.getItem('reachy.ws.v1.laptop')") is None
    p.pg.reload()
    p.pg.wait_for_function("window.WS && document.querySelector('.estop')")
    assert p.state()["preset"] == "focus"
    p.pg.keyboard.press("Alt+Shift+Digit3")
    assert set(p.state()["vis"]) == {"cam", "ctl", "state", "score"}
    p.pg.keyboard.press("Alt+Shift+Digit4")
    assert len(p.state()["vis"]) == 7


def test_close_minimise_maximise_add_and_shortcuts(mk):
    p = mk(1920, 1080).open()
    p.pg.click("[data-p=lab] [data-act=close]")
    assert "lab" not in p.state()["vis"] and "lab" in p.state()["closed"]
    p.pg.click("[data-p=face] [data-act=min]")
    assert "face" not in p.state()["vis"] and "face" in p.state()["min"]
    p.pg.click("[data-menu=add]")
    assert p.pg.locator("#menu [data-addpane]").count() == 2
    p.pg.click("#menu [data-addpane=lab]")
    assert "lab" in p.state()["vis"]
    p.pg.keyboard.press("Alt+Digit6")                       # face chip (6th): reopens the minimised pane
    assert "face" in p.state()["vis"]
    p.pg.keyboard.press("Alt+Digit1")                       # talk toggles closed
    assert "talk" not in p.state()["vis"]
    p.pg.keyboard.press("Alt+Digit1")
    assert "talk" in p.state()["vis"]
    p.pg.click("[data-p=state] [data-act=max]")
    assert p.pg.locator(".pane.maxed[data-p=state]").count() == 1
    p.pg.keyboard.press("Escape")
    assert p.pg.locator(".pane.maxed").count() == 0
    p.pg.click("[data-p=ctl] [data-act=close]")
    p.pg.reload()
    p.pg.wait_for_function("window.WS && document.querySelector('.estop')")
    assert "ctl" in p.state()["closed"] and "ctl" not in p.state()["vis"]


def test_splitter_size_is_remembered(mk):
    p = mk(1920, 1080).open()
    before = p.pg.evaluate("document.querySelector('[data-p=talk]').getBoundingClientRect().width")
    box = p.pg.locator(".split.v").first.bounding_box()
    p.pg.mouse.move(box["x"] + box["width"] / 2, box["y"] + 200)
    p.pg.mouse.down()
    p.pg.mouse.move(box["x"] + 140, box["y"] + 200, steps=8)
    p.pg.mouse.up()
    moved = p.pg.evaluate("document.querySelector('[data-p=talk]').getBoundingClientRect().width")
    assert moved > before + 60
    p.pg.reload()
    p.pg.wait_for_function("window.WS && document.querySelector('.estop')")
    p.pg.wait_for_timeout(300)
    again = p.pg.evaluate("document.querySelector('[data-p=talk]').getBoundingClientRect().width")
    assert abs(again - moved) < 6
    assert _no_overflow(p)


def test_drag_a_pane_to_swap_places(mk):
    p = mk(1920, 1080).open()
    order = lambda: p.pg.evaluate("[...document.querySelectorAll('.pane')].map(e=>e.dataset.p)")  # noqa: E731
    first = order()
    a = p.pg.locator("[data-p=talk] .grip").bounding_box()
    b = p.pg.locator("[data-p=ctl] .ph").bounding_box()
    p.pg.mouse.move(a["x"] + 8, a["y"] + 8)
    p.pg.mouse.down()
    p.pg.mouse.move(b["x"] + 60, b["y"] + 10, steps=8)
    p.pg.mouse.up()
    after = order()
    assert after[first.index("talk")] == "ctl" and after[first.index("ctl")] == "talk"


def test_phone_tabs_swipe_and_remembered_tab(mk):
    p = mk(390, 844).open()
    assert p.state()["tab"] == "talk"
    p.pg.mouse.move(300, 300)
    p.pg.mouse.down()
    p.pg.mouse.move(90, 304, steps=6)
    p.pg.mouse.up()
    assert p.state()["tab"] == "state"
    p.pg.click("[data-tab=score]")
    p.pg.reload()
    p.pg.wait_for_function("window.WS && document.querySelector('.estop')")
    assert p.state()["tab"] == "score"
    assert p.pg.locator(".mini").count() == 1               # mini-strip always present


def test_real_data_in_inspector_conversation_and_score(mk):
    p = mk(1920, 1080).open()
    p.pg.wait_for_timeout(800)
    insp = p.pg.inner_text("[data-p=state]")
    assert "Sleep" in insp and "Sleep lock" in insp.replace("SLEEP LOCK", "Sleep lock") and "On" in insp
    talk = p.pg.inner_text("[data-p=talk]")
    assert "hello reachy" in talk and "Hi! What can I do?" in talk
    assert p.pg.locator("[data-p=talk] img").count() == 0, "transcript text must be escaped"
    score = p.pg.inner_text("[data-p=score]")
    assert "wave_back" in score and "okay_nabu" in score
    assert "preview" in score.lower()                       # tools lane is labelled preview
    assert "preview" in p.pg.inner_text("[data-p=lab]").lower()


def test_controls_and_estop_use_the_existing_endpoints(mk):
    p = mk(1920, 1080).open()
    p.pg.click("[data-do='mode:sleep']")
    p.pg.click("[data-do='mode:chat']")
    p.pg.click("[data-do='head:reset']")
    p.pg.click("[data-do='tog:sfx']")
    p.pg.click(".estop")
    p.pg.wait_for_timeout(400)
    sent = [x for x in p.posts]
    paths = {path for _, path in sent}
    assert {"sleep", "wake", "control/reset_head", "primitives/animation_audio", "control/terminate_motors"} <= paths
    assert ("PUT", "primitives/animation_audio") in sent


def test_camera_stream_is_not_requested_until_asked(mk):
    p = mk(1920, 1080).open()
    seen = []
    p.pg.on("request", lambda r: seen.append(r.url) if "stream.mjpg" in r.url else None)
    p.pg.wait_for_timeout(1200)
    assert seen == [] and p.pg.locator(".camimg").count() == 0
    p.pg.locator("[data-do='cam:view']").locator("visible=true").click()
    p.pg.wait_for_timeout(500)
    assert any("stream.mjpg" in u for u in seen)
    p.pg.locator("[data-do='cam:view']").locator("visible=true").click()
    assert p.pg.locator(".camimg").count() == 0

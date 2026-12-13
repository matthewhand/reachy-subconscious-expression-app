"""Real Chromium checks for Companion, Studio and Operations.

Nothing listens on a port. Serve only the split Jinja templates and bundled
assets. Playwright answers every API request and state socket in memory.
Set REACHY_UI_SHOTS to an evidence directory to retain masked screenshots.
"""
from __future__ import annotations

import json
import mimetypes
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined

pw = pytest.importorskip("playwright.sync_api")
WEB = Path(__file__).resolve().parents[2] / "reachy_subconscious_expression_app" / "webui"
TEMPLATES = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=True,
                        undefined=StrictUndefined)
ORIGIN = "https://split.invalid"
VIEWS = [(320, 537), (360, 800), (390, 844), (768, 1024), (1024, 768),
         (1280, 720), (1920, 1080), (2560, 1080)]
APPS = {
    "/companion": "talk rest watch direct activity routines",
    "/workbench/studio": "voices personas expressions poses prompts audio intros",
    "/workbench/operations": "voice services events settings tools security lab",
}
PAGES = {base + ("/" + sub if sub else ""): (base.split("/")[-1], sub or "home")
         for base, subs in APPS.items() for sub in ["", *subs.split()]}
THEME = "reachy.split.theme"
HANGUP = "/control/terminate_conversation"
ESTOP = "/control/terminate_motors"


@pytest.fixture(scope="module")
def browser():
    if not hasattr(pw.BrowserContext, "route_web_socket"):
        pytest.skip("Playwright 1.48+ required for offline socket interception")
    with pw.sync_playwright() as driver:
        try:
            chrome = driver.chromium.launch(headless=True, args=["--mute-audio"])
        except pw.Error as exc:
            pytest.skip(f"Chromium unavailable: {exc}")
        yield chrome
        chrome.close()


def snapshot():
    now = time.time()
    return {
        "guardian": {"state": "LISTENING", "online": True, "liveness": "online",
                     "updated_at": now, "wake_word_armed": True, "motor_estop": False,
                     "guard_mode_engaged": False, "sleep_locked": False},
        "subconscious": {"motors_at_rest": True},
        "conscious": {"alive": True, "session_id": "example"},
        "current_persona": {"name": "Reachy", "id": "reachy"},
        "processing_scope": "lan",
        "quiet_mode": {"active": False},
        "audio": {},
        "voice_route": {"active": "Haru", "preferred": "Pipecat", "reason": None, "latency_ms": None},
        "queue": {"pending": 0},
        "transcript": [
            {"ts": now - 15, "role": "user", "text": "How are you?"},
            {"ts": now - 12, "role": "assistant", "text": "Ready for a chat."},
        ],
    }


class Session:
    def __init__(self, browser, width, height):
        self.context = browser.new_context(
            viewport={"width": width, "height": height}, service_workers="block",
            is_mobile=width < 700, has_touch=width < 700, reduced_motion="reduce",
        )
        self.context.route("**/*", self.route)
        self.context.route_web_socket("**/*", self.socket)
        self.errors = []
        self.writes = []
        self.sockets = []
        self.state = snapshot()
        self.page = self.context.new_page()
        self.page.set_default_timeout(4000)
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.add_init_script("""
            const forbidden = () => { console.error('Unexpected media access'); throw Error('media'); };
            if (navigator.mediaDevices) {
              navigator.mediaDevices.getUserMedia = forbidden;
              navigator.mediaDevices.getDisplayMedia = forbidden;
            }
            HTMLMediaElement.prototype.play = forbidden;
            window.AudioContext = window.webkitAudioContext = forbidden;
        """)

    def socket(self, ws):
        if ws.url != "wss://split.invalid/ws/state?view=split":
            self.errors.append("Unexpected socket")
            return ws.close()
        self.sockets.append(ws)
        self.push()

    def push(self):
        frame = {key: self.state[key] for key in
                 ("guardian", "subconscious", "conscious", "current_persona", "queue", "voice_route")}
        frame.update(ts=time.time(), signals={}, header={
            "processing_scope": self.state["processing_scope"],
            "quiet_mode": self.state["quiet_mode"],
        })
        self.sockets[-1].send(json.dumps(frame))

    def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        if (url.scheme, url.netloc) != ("https", "split.invalid"):
            self.errors.append("Unexpected external request")
            return route.abort()
        if request.method != "GET":
            self.writes.append((request.method, path))
            if path in (HANGUP, ESTOP):
                verb = "terminate_conv" if path == HANGUP else "kill_motors"
                return route.fulfill(json={"ok": True, "verb": verb})
            return route.fulfill(json={"ok": True})
        if path in PAGES:
            app, section = PAGES[path]
            html = TEMPLATES.get_template("split/shell.html").render(app_id=app, section=section, is_admin=False)
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if path.startswith(("/static/split/", "/static/mode-poses/")):
            source = (WEB / path[1:]).resolve()
            if source.is_relative_to(WEB / "static") and source.suffix in {".css", ".js", ".jpg", ".svg"}:
                return route.fulfill(body=source.read_bytes(), content_type=mimetypes.guess_type(path)[0])
        data = self.responses()
        if path in data:
            return route.fulfill(json=data[path])
        self.errors.append("Unmocked GET " + path)
        route.abort()

    def responses(self):
        profile = dict.fromkeys("pipeline stt llm llm_fallback tts diarizer persona".split(), "local")
        option = {"id": "local", "label": "Local", "allowed": True, "egress": "local"}
        persona = {**self.state["current_persona"], "description": "Curious and friendly."}
        now = time.time()
        return {
            # The route projection exists only on the opt-in WebSocket.
            "/state": {k: v for k, v in self.state.items() if k != "voice_route"},
            "/api/status": {"services": []},
            "/routing": {"engines": []},
            "/health/panel.json": {"ts": now, "load": {}, "audio": {}, "turns": []},
            "/notify/quiet": self.state["quiet_mode"],
            "/personas/current": persona,
            "/personas/list": {"personas": [persona, {"id": "nova", "name": "Nova"}]},
            "/voice_profiles": {"default": {"profile": profile, "sources": dict.fromkeys(profile, "saved"),
                                            "persona_name": persona["name"], "worst_egress": "local"}},
            "/voice_profiles/options": {"options": dict.fromkeys(profile, [option])},
            "/primitives/animation_audio": {"pick_filter": "all", "enabled": False,
                                            "with_sound": [], "silent": ["nod"]},
            "/primitives": {"emotions": [{"name": "nod", "description": "A gentle nod",
                                          "mood_categories": ["calm"]}],
                            "dances": [], "mood_categories": ["calm"]},
            "/prompts/default": {"current": "Hello", "default": "Welcome"},
            "/notify/intro_pool_mode": {"mode": "fixed", "modes": ["fixed", "by_source", "random_pool"]},
            "/audio/volume": {"volume_pct": 35, "speakers_muted": False},
            "/listening": {"enabled": True},
            "/control/conversation": {"enabled": True},
            "/wake_words/armed": {"default": "hello_reachy"},
            "/night_volume": {"enabled": True, "start": "22:00", "end": "07:30", "volume_pct": 25},
            "/diary/data": {"entries": [{"ts": now - 25, "primitive": "nod", "mode": "idle"}]},
            "/events/modes": {"events": [{"ts": now - 40, "kind": "mode", "from": "idle", "to": "chat"}]},
            "/transcript": {"events": self.state["transcript"]},
            "/events": {"events": [], "count": 0, "lanes_live": {}},
        }

    def open(self, path):
        self.page.goto(ORIGIN + path)
        self.page.wait_for_function("document.querySelector('#connection').dataset.status === 'online'")
        self.page.evaluate("document.fonts.ready")
        self.page.evaluate("""new Promise(resolve =>
            requestAnimationFrame(() => requestAnimationFrame(resolve)))""")
        if path.startswith("/workbench/studio/") and not path.endswith("/poses"):
            self.page.wait_for_selector("#st-editor")
        assert not self.errors, (path, self.errors)
        assert not self.writes, (path, self.writes)


@pytest.fixture
def session(browser, request):
    client = Session(browser, *getattr(request, "param", (1280, 720)))
    yield client
    client.context.close()
    assert not client.errors


def shot(page, name):
    if directory := os.getenv("REACHY_UI_SHOTS"):
        page.screenshot(path=Path(directory) / f"split_{name}.png", animations="disabled",
                        mask=[page.locator("video,canvas,img[src*='/camera'],img[src*='/guard/']")])


# Hit-test each control at its centre after vertical scrolling. Merely finding
# a button in the DOM misses clipped panels and controls behind sticky bars.
LAYOUT = """
() => {
  const problems = [];
  const root = document.documentElement;
  if (innerWidth < Math.max(root.scrollWidth, document.body.scrollWidth))
    problems.push('horizontal overflow');
  const hit = (e) => {
    const r = e.getBoundingClientRect();
    const target = document.elementFromPoint(r.x + r.width/2, r.y + r.height/2);
    return e.contains(target) && r.left >= -0.5 && r.right <= innerWidth + .5;
  };
  const stops = () => {
    for (const id of ['estop', 'hangup', 'theme-toggle', 'connection']) {
      const e = document.getElementById(id);
      const r = e.getBoundingClientRect();
      if (r.top < 0 || r.bottom > innerHeight || !hit(e)) problems.push(id + ' unreachable');
    }
  };
  stops();
  for (const e of document.querySelectorAll('header.shell-bar a, main a[href], button, input, select, textarea, summary')) {
    if (!e.checkVisibility({visibilityProperty:true}) || !e.getClientRects().length) continue;
    const target = e.matches('input[type=checkbox],input[type=radio]') ? e.labels[0] || e : e;
    const r = target.getBoundingClientRect();
    const label = e.id || e.name || e.innerText.trim().slice(0, 24);
    if (innerWidth < 700 && (r.width < 44 || r.height < 44))
      problems.push(label + ' ' + r.width + 'x' + r.height);
    target.scrollIntoView({block:'center', behavior:'instant'});
    if (!hit(target)) problems.push(label + ' unreachable');
  }
  window.scrollTo(0,root.scrollHeight);
  stops();
  window.scrollTo(0,0);
  return problems;
}
"""


@pytest.mark.parametrize("session", VIEWS, indirect=True, ids=[f"{w}x{h}" for w, h in VIEWS])
@pytest.mark.parametrize("base", APPS)
def test_all_screens(session, base):
    page = session.page
    w, h = page.viewport_size["width"], page.viewport_size["height"]
    page.add_init_script(f"localStorage.setItem('{THEME}', 'dark')")
    issues = {}
    for path, (app, section) in PAGES.items():
        if path != base and not path.startswith(base + "/"):
            continue
        session.open(path)
        assert page.evaluate("innerWidth") == w
        assert not page.locator("video,audio,iframe").count()
        assert not page.locator("a[href*='token=']").count()
        assert "How are you?" not in page.locator("body").inner_text()
        assert page.locator("html").get_attribute("data-theme") == "dark"
        assert page.locator("main h1").first.is_visible()
        assert page.locator("main :is(a[href], button, summary):visible").count() > 0
        assert page.locator(".shell-nav [aria-current=page]").get_attribute("href") == base
        assert page.locator(".shell-tools a").get_attribute("href") == "/glance"
        if problems := page.evaluate(LAYOUT):
            issues[path] = problems
        if section == "home":
            shot(page, f"{app}_{w}x{h}_dark")
        assert session.writes == []
    assert not issues, issues


@pytest.mark.parametrize("base", APPS)
def test_light_theme_and_reloading(session, base):
    page = session.page
    session.open(base)
    app = PAGES[base][0]
    default = "dark" if app == "operations" else "light"
    assert page.locator("html").get_attribute("data-theme") == default
    page.locator("#theme-toggle").click()
    selected = "light" if default == "dark" else "dark"
    assert page.evaluate(f"localStorage.getItem('{THEME}')") == selected
    if selected == "dark":
        page.locator("#theme-toggle").click()
    session.open(base)
    assert page.locator("html").get_attribute("data-theme") == "light"
    assert not page.evaluate(LAYOUT)
    shot(page, f"{app}_1280x720_light")


def tap(page, selector):
    box = page.locator(selector).bounding_box()
    point = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    cdp.detach()


@pytest.mark.parametrize("session", VIEWS[:3], indirect=True)
def test_touch_navigation_and_separate_stops(session):
    page = session.page
    session.open("/companion")
    for base in ("/workbench/studio", "/workbench/operations", "/companion"):
        tap(page, f'.shell-nav a[href="{base}"]')
        page.wait_for_url(ORIGIN + base)
        page.wait_for_selector('#connection[data-status="online"]')
        assert not session.writes
    for selector, endpoint in [("#hangup", HANGUP), ("#estop", ESTOP)]:
        with page.expect_response(ORIGIN + endpoint):
            tap(page, selector)
        label = "Hang-up" if endpoint == HANGUP else "E-stop"
        pw.expect(page.locator("#notice")).to_contain_text(label + " requested")
    assert session.writes == [("POST", HANGUP), ("POST", ESTOP)]


def test_socket_loss_disarms_and_reconnect_does_not_replay(session):
    page = session.page
    session.open("/companion/talk")
    active = page.locator('[data-cp-field="active"]')
    preferred = page.locator('[data-cp-field="preferred"]')
    pw.expect(active).to_contain_text("Haru")
    pw.expect(preferred).to_contain_text("Pipecat")
    with page.expect_response(ORIGIN + HANGUP):
        page.locator("#hangup").click()
    assert len(session.sockets) == 1
    session.sockets[-1].close()
    pw.expect(page.locator("#connection")).to_have_attribute("data-status", "offline")
    assert page.locator("#hangup").is_disabled()
    assert page.locator("#estop").is_enabled()
    assert "Haru" not in active.inner_text()
    pw.expect(page.locator("#connection")).to_have_attribute("data-status", "online")
    pw.expect(active).to_contain_text("Haru")
    assert len(session.sockets) == 2
    session.state["guardian"].update(state="IDLE", motor_estop=True)
    session.state["conscious"]["alive"] = False
    session.push()
    pw.expect(page.locator("#connection")).to_have_text("E-stopped")
    assert page.locator("#hangup").is_disabled()
    assert "Haru" not in active.inner_text()
    assert session.writes == [("POST", HANGUP)]


def test_cross_app_links_preserve_theme_without_exposing_private_text(session):
    page = session.page
    # The character's name is display text, even when it resembles markup.
    name = "A <em>curious</em> friend"
    session.state["current_persona"]["name"] = name
    session.open("/companion")
    page.locator("#theme-toggle").click()
    page.locator("main a[href='/companion/talk']").first.click()
    pw.expect(page.locator('[data-cp-field="persona"]')).to_have_text(name)
    page.locator("main a[href='/workbench/studio/personas']").click()
    pw.expect(page.locator("#st-fields")).to_contain_text(name)
    assert not page.locator("#st-fields em").count()
    assert page.locator("html").get_attribute("data-theme") == "dark"
    assert name not in page.evaluate("JSON.stringify(localStorage)")
    assert not session.writes


@pytest.mark.parametrize("view", ["security", "tools"])
def test_family_has_no_admin_shortcuts(session, view):
    session.open("/workbench/operations/" + view)
    main = session.page.locator("main")
    assert main.locator('a:is([href="/credentials"],[href="/agents"],[href="/mcp_bridges"])').count() == 0
    assert "Admin access required" in main.inner_text()



def test_older_http_snapshot_cannot_overwrite_live_state(session):
    page = session.page
    pending = []
    page.route(ORIGIN + "/state", lambda route: pending.append(route))
    session.open("/companion/talk")
    assert len(pending) == 1
    # Hold the initial GET until the socket has reported a newer state.
    active = page.locator('[data-cp-field="active"]')
    pw.expect(active).to_have_text("Haru")
    session.state["guardian"]["motor_estop"] = True
    session.push()
    pw.expect(page.locator("#connection")).to_have_text("E-stopped")
    page.evaluate("() => { window.inFlight = Reachy.refresh(); }")
    pending[0].fulfill(json=snapshot())
    page.evaluate("window.inFlight")
    assert len(pending) == 1
    assert page.locator("#connection").inner_text() == "E-stopped"
    assert page.locator("#estop").is_enabled()
    assert not session.writes


@pytest.mark.parametrize("selector,endpoint", [("#estop", ESTOP), ("#hangup", HANGUP)])
def test_unconfirmed_stop_does_not_claim_success_or_retry(session, selector, endpoint):
    page = session.page
    session.open("/companion")
    requests = []

    def refuse(route):
        requests.append(route.request.method)
        route.fulfill(json={"ok": False, "error": "synthetic internal detail"})

    page.route(ORIGIN + endpoint, refuse)
    page.locator(selector).click()
    notice = page.locator("#notice")
    pw.expect(notice).to_have_attribute("data-kind", "error")
    assert "unconfirmed" in notice.inner_text().lower()
    assert "synthetic internal detail" not in page.locator("body").inner_text()
    assert page.locator(selector).is_enabled()
    session.sockets[-1].close()
    pw.expect(page.locator("#connection")).to_have_attribute("data-status", "offline")
    pw.expect(page.locator("#connection")).to_have_attribute("data-status", "online")
    assert requests == ["POST"]
    assert not session.writes


@pytest.mark.parametrize("selector,endpoint,reply", [
    ("#estop", ESTOP, {"ok": True, "verb": "terminate_conv"}),
    ("#hangup", HANGUP, {"ok": True, "verb": "kill_motors"}),
    ("#hangup", HANGUP, {}),
])
def test_stop_requires_matching_receipt(session, selector, endpoint, reply):
    session.open("/workbench/studio")
    page = session.page
    requests = []

    def respond(route):
        requests.append(route.request.method)
        route.fulfill(json=reply)

    page.route(ORIGIN + endpoint, respond)
    page.locator(selector).press("Enter")
    notice = page.locator("#notice")
    pw.expect(notice).to_be_visible()
    assert notice.get_attribute("data-kind") == "error"
    assert "unconfirmed" in notice.inner_text().lower()
    assert requests == ["POST"] and not session.writes


@pytest.mark.parametrize("path,field,missing", [
    ("/companion/talk", '[data-cp-field="active"]', "—"),
    ("/workbench/operations/voice", '[data-reading="active"]', "Unknown"),
])
def test_refresh_never_borrows_previous_call_provider(session, path, field, missing):
    session.open(path)
    page = session.page
    active = page.locator(field)
    pw.expect(active).to_have_text("Haru")
    page.evaluate("Reachy.refresh()")
    assert active.inner_text() == "Haru"
    session.state["conscious"]["session_id"] = "next-call"
    page.evaluate("Reachy.refresh()")
    assert active.inner_text() == missing
    session.state["voice_route"]["active"] = "Pipecat"
    session.push()
    pw.expect(active).to_have_text("Pipecat")
    assert not session.writes


@pytest.mark.parametrize("session", [(360, 800), (1280, 720)], indirect=True)
def test_real_root_keyboard_navigation(session, monkeypatch):
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server

    monkeypatch.setenv("REACHY_WEBUI_HOME", "companion")
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fixture-family")
    client = TestClient(server.app, follow_redirects=False, client=("viewer.invalid", 40400))
    page = session.page
    # Resolve the actual redirect in-process. Browser interception does
    # not cover a redirected request, so never forward a 307 to the network.
    redirect = client.get("/")
    assert redirect.status_code == 307 and redirect.headers["location"] == "/companion"
    seen = []

    def document(route):
        path = urlsplit(route.request.url).path
        seen.append(path)
        response = client.get(path, headers={"Authorization": "Bearer fixture-family"})
        assert response.status_code == 200
        route.fulfill(body=response.content, content_type=response.headers["content-type"])

    for path in APPS:
        page.route(ORIGIN + path, document)
    session.open(redirect.headers["location"])
    assert seen == ["/companion"]
    page.keyboard.press("Tab")
    pw.expect(page.locator(".shell-skip")).to_be_focused()
    page.keyboard.press("Enter")
    pw.expect(page.locator("#main")).to_be_focused()
    for target in ("/workbench/studio", "/workbench/operations", "/companion"):
        page.locator(f'.shell-nav a[href="{target}"]').press("Enter")
        page.wait_for_url(ORIGIN + target)
        pw.expect(page.locator("#connection")).to_have_text("Online")
        assert seen[-1] == target
    assert not session.writes

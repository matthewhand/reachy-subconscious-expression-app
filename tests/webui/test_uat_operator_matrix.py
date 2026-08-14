"""UAT matrix — structural + API smoke for operator-critical surfaces.

These tests do not require a live robot. They prove the shipped WebUI factory
exposes documented operator surfaces (pages, control verbs, guard APIs, dual-audio)
and that known regression guardrails still hold in rendered HTML.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server


@pytest.fixture
def client():
    return TestClient(server.app)


# ---------------------------------------------------------------------------
# Pages — documented operator entry points must load
# ---------------------------------------------------------------------------

OPERATOR_PAGES = [
    ("/glance", ["mode-tabs", "data-testid=\"mode-sleep\"", "data-testid=\"mode-wake\"",
                 "data-testid=\"mode-guard\"", "data-testid=\"mode-puppet\"",
                 "topbar-terminate-motors", "topbar-announce-toggle",
                 "topbar-sfx-toggle", "topbar-volume", "topbar-volume-slider"]),
    ("/settings", ["settings-section-vision", "guard-gallery-browser", "guardGalleryBrowser"]),
    ("/voice", ["voice", "preview", "arm"]),  # Speak preview path
    ("/animation_audio", ["animation-audio", "animation-sound-master"]),
    ("/wake_words", ["wake"]),
    ("/credentials", ["credential"]),
    ("/integrations", ["integration"]),
    ("/diary", ["diary"]),
    ("/personas", ["persona"]),
    ("/signals", ["signal"]),
    ("/backends", ["backend"]),
    ("/agents", ["agent"]),
    ("/mcp_bridges", ["mcp"]),
]


@pytest.mark.parametrize("path,needles", OPERATOR_PAGES)
def test_uat_operator_page_loads(client, path, needles):
    r = client.get(path)
    assert r.status_code == 200, f"{path} -> {r.status_code}"
    body = r.text.lower()
    for n in needles:
        assert n.lower() in body, f"{path} missing marker {n!r}"


# ---------------------------------------------------------------------------
# Guardrails — never ship broken Alpine / live bloat
# ---------------------------------------------------------------------------

def test_uat_glance_no_raw_js_dump_between_body_and_header(client):
    body = client.get("/glance").text
    start = body.find("<body")
    assert start >= 0
    end = None
    for marker in ['">\n  <script>', '">\n  <a class="skip-link"', '">\n  <header']:
        j = body.find(marker, start)
        if j >= 0:
            end = j + 2
            break
    assert end is not None
    between = body[end:body.find("<header", end)]
    assert "killMotors" not in between
    assert "pick_filter" not in between


def test_uat_body_xdata_has_no_double_quotes(client):
    """Rendered base chrome: x-data attr must not contain raw "."""
    body = client.get("/glance").text
    m = re.search(r'x-data="(\{)', body)
    assert m
    # Find intended close }\" x-init
    i = m.start() + len('x-data="')
    close = body.find('}" x-init=', i)
    if close < 0:
        close = body.find('}">', i)
    assert close > i
    chunk = body[i:close + 1]
    assert '"' not in chunk, "double-quote inside body x-data breaks Alpine"


def test_uat_notif_modal_cloaked(client):
    assert 'x-show="showNotifModal" x-cloak' in client.get("/glance").text


def test_uat_speak_not_hard_disabled_on_announce(client):
    t = client.get("/glance?mode=puppet").text
    assert 'data-testid="puppet-tts-play"' in t
    assert ':disabled="!announceOn' not in t
    assert "ttsBusy" in t
    # Tip honesty: mute-all latch disables Speak (not mere announce off)
    assert "speakersMutedNow()" in t


def test_uat_live_guard_has_no_full_gallery_browser(client):
    t = client.get("/glance?mode=guard").text
    assert 'data-testid="guard-gallery-grid"' not in t
    assert 'data-testid="guard-panorama-open"' not in t
    assert 'data-testid="guard-zone-live"' in t
    assert 'data-testid="guard-pan-left"' in t


def test_uat_settings_has_gallery_and_panorama(client):
    t = client.get("/settings").text
    assert 'data-testid="guard-gallery-browser"' in t
    assert 'data-testid="guard-panorama-open"' in t
    assert "/guard/gallery" in t
    assert "/guard/gallery/pin" in t


# ---------------------------------------------------------------------------
# Control verbs — documented lifecycle APIs accept POST
# ---------------------------------------------------------------------------

CONTROL_POSTS = [
    "/sleep",
    "/wake",
    "/control/terminate_motors",
    "/control/terminate_conversation",
    "/control/reset_head",
    "/control/stand_up_straight",
]


@pytest.mark.parametrize("path", CONTROL_POSTS)
def test_uat_control_verb_post_ok(client, path):
    r = client.post(path)
    # 200 with {ok: true/false} or 422 body validation — not 404/405
    assert r.status_code in (200, 400, 422), f"{path} -> {r.status_code} {r.text[:200]}"


def test_uat_guard_control_family(client):
    for path, body in [
        ("/guard/pan", {"direction": "center"}),
        ("/guard/patrol", {"enabled": True}),
        ("/guard/head_pitch", {"pitch": 0}),
    ]:
        r = client.post(path, json=body)
        assert r.status_code in (200, 400), f"{path} -> {r.status_code}"


def test_uat_guard_gallery_list_and_sessions(client):
    r = client.get("/guard/gallery?offset=0&limit=5")
    assert r.status_code == 200
    j = r.json()
    assert "entries" in j and "count" in j
    r2 = client.get("/guard/panorama/sessions")
    assert r2.status_code == 200
    assert "sessions" in r2.json()


def test_uat_state_and_audio_layers(client):
    r = client.get("/state")
    assert r.status_code == 200
    j = r.json()
    assert "subconscious" in j or "guardian" in j
    # dual-audio surface on state when header builders work
    if "audio" in j:
        assert isinstance(j["audio"], dict)


def test_uat_dual_audio_config_routes(client):
    r = client.put("/config/tts_enabled", json={"enabled": False})
    assert r.status_code in (200, 400, 422)
    r2 = client.put("/primitives/animation_audio", json={"enabled": False})
    assert r2.status_code in (200, 400, 422)


def test_uat_glance_mode_panels_present(client):
    t = client.get("/glance").text
    for tid in ("panel-sleep", "panel-active", "panel-guard", "panel-puppet",
                "express-fire-btn", "puppet-tts-play", "active-hangup",
                "guard-patrol-hold", "guard-head-pitch"):
        assert f'data-testid="{tid}"' in t, tid


def test_uat_sleep_mode_hosts_wake_word_pad(client):
    """Sleep operator surface: wake-word pad + listening labels + route legend."""
    t = client.get("/glance?mode=sleep").text
    for tid in (
        "sleep-wake-pad",
        "sleep-wake-list",
        "sleep-wake-route-legend",
        "sleep-listening",
        "sleep-wakeup-toggle",
        "sleep-wakeup-off",
        "sleep-wakeup-on",
        "sleep-wake-save",
    ):
        assert f'data-testid="{tid}"' in t, tid
    # Per-word state labels (not off/armed jargon as primary button text)
    assert "Not listening" in t
    assert "Listening" in t
    # Pad wired via companion script (API path lives there, not in HTML)
    assert "glance_mode.js" in t


def test_uat_topbar_safety_chrome(client):
    t = client.get("/glance").text
    for tid in ("topbar-terminate-motors", "topbar-hangup", "topbar-estop-latch",
                "topbar-quiet-enable", "topbar-hotkey-legend", "window.reachyFetch"):
        if tid.startswith("window."):
            assert tid in t
        else:
            assert f'data-testid="{tid}"' in t or tid in t


def test_uat_openapi_exposes_core_paths(client):
    paths = client.get("/openapi.json").json()["paths"]
    required = [
        "/glance", "/settings", "/sleep", "/wake",
        "/control/terminate_motors", "/guard/pan", "/guard/gallery",
        "/guard/panorama", "/voice/preview", "/primitives/animation_audio",
        "/state",
    ]
    for p in required:
        assert p in paths, f"missing openapi path {p}"


# ---------------------------------------------------------------------------
# Auth enforce: redirects must keep ?token=
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path,expect_prefix", [
    ("/?token=test-family-token", "/glance"),
    ("/express?token=test-family-token", "/glance?mode=puppet"),
    ("/guard?token=test-family-token", "/glance?mode=guard"),
    ("/motors?token=test-family-token", "/glance?mode=puppet"),
    ("/behaviours?token=test-family-token", "/settings"),
    ("/overview?token=test-family-token", "/glance"),
])
def test_uat_redirects_preserve_token(client, path, expect_prefix):
    r = client.get(path, follow_redirects=False)
    assert r.status_code in (307, 302), f"{path} -> {r.status_code}"
    loc = r.headers.get("location") or ""
    assert loc.startswith(expect_prefix.split("?")[0]) or expect_prefix in loc, loc
    assert "token=test-family-token" in loc, f"token dropped: {loc}"


def test_uat_voice_preview_accepts_arm(client, tmp_path, monkeypatch):
    """Speak-arm: arm=1 turns announce gate on when default-off."""
    from reachy_subconscious_expression_app.tts import gate as tts_gate
    from reachy_subconscious_expression_app.expression import animation_audio as aa
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    # Isolate SFX policy so host mute-all latch cannot block Speak
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    tts_gate.set_enabled(False)
    assert tts_gate.enabled() is False

    # Without arm: honest refuse while gate off
    r0 = client.post("/voice/preview", data={"text": "no arm", "arm": ""})
    assert r0.status_code == 200
    j0 = r0.json()
    assert j0.get("ok") is False
    assert "off" in (j0.get("error") or "").lower() or j0.get("hint")

    # With arm=1: gate turns on (speak may still fail audio in hermetic CI)
    r = client.post("/voice/preview", data={"text": "UAT arm check", "arm": "1"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("announce_armed") is True
    assert tts_gate.enabled() is True


def test_uat_signals_mounts_ambient_chart_and_history(client):
    html = client.get("/signals").text
    assert 'data-testid="signals-page"' in html
    assert 'data-testid="ambient-chart"' in html
    assert "ambient_chart.js" in html
    assert "<template x-for=" in html
    assert "Auto-quiet history" in html
    assert "hud-box-" not in html  # slim live — HUD is settings config
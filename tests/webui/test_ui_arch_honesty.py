"""UI + architecture honesty: Hang up, Fire, poster token, Wake-up, overview.

Source-contract tests (no browser, no POST /wake, no secrets printed).
"""

from __future__ import annotations

from pathlib import Path

BASE = Path("reachy_subconscious_expression_app/webui/templates/base.html")
GLANCE = Path("reachy_subconscious_expression_app/webui/templates/glance.html")
OVERVIEW = Path(
    "reachy_subconscious_expression_app/webui/templates/_overview_strip.html"
)
GLANCE_JS = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js")


def test_topbar_hangup_gated_on_chat_live():
    html = BASE.read_text(encoding="utf-8")
    i = html.find('data-testid="topbar-hangup"')
    assert i > 0
    chunk = html[i : i + 450]
    assert 'x-show="chatLive()"' in chunk
    assert "chatLive()" in html[html.find("async hangUpChat()") : html.find("async hangUpChat()") + 200]
    keys = html[html.find("onGlobalKey") : html.find("onGlobalKey") + 1800]
    assert "chatLive()" in keys[keys.find("'h'") : keys.find("'h'") + 220]


def test_active_hangup_gated_on_chat_live():
    html = GLANCE.read_text(encoding="utf-8")
    i = html.find('data-testid="active-hangup"')
    assert i > 0
    chunk = html[i : i + 280]
    assert 'x-show="chatLive()"' in chunk


def test_kiosk_poster_binds_token_url():
    html = GLANCE.read_text(encoding="utf-8")
    i = html.find('data-testid="glance-stage-poster"')
    assert i > 0
    chunk = html[i : i + 200]
    assert "_url('/camera/latest.jpg')" in chunk
    assert 'src="/camera/latest.jpg"' not in chunk


def test_fire_title_does_not_claim_sleep_blocks():
    html = GLANCE.read_text(encoding="utf-8")
    fire = html[html.find("express-fire-btn") : html.find("express-preview-btn")]
    assert "Blocked in Sleep" not in fire
    assert "e-stop" in fire.lower() or "E-stop" in fire


def test_wake_listening_starts_unknown_until_get():
    js = GLANCE_JS.read_text(encoding="utf-8")
    assert "wakeListening: null" in js
    assert "wakeListening: true" not in js
    html = GLANCE.read_text(encoding="utf-8")
    off = html[html.find("sleep-wakeup-off") : html.find("sleep-wakeup-on")]
    assert "wakeListening === false" in off
    assert ":class=\"!wakeListening" not in off


def test_overview_hint_requires_in_call_for_hangup_copy():
    html = OVERVIEW.read_text(encoding="utf-8")
    i = html.find("hintLine() {")
    assert i > 0
    body = html[i : i + 900]
    assert "this.inCall" in body
    assert "Starting chat" in body
    onws = html[html.find("onWs(st)") : html.find("onWs(st)") + 700]
    assert "st.conscious" in onws
    assert "session_id" in onws

"""Promoted daily schedule page (calendar icon + Modes rail)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


def test_schedule_page_renders(client):
    r = client.get("/schedule")
    assert r.status_code == 200
    t = r.text
    assert 'data-testid="schedule-page"' in t
    assert 'data-testid="lab-rhythm-apply"' in t
    assert "Apply to robot" in t
    assert "/static/schedule.js" in t
    assert "/static/schedule.css" in t


def test_schedule_js_applies_night_volume():
    js = Path(
        "reachy_subconscious_expression_app/webui/static/schedule.js"
    ).read_text(encoding="utf-8")
    assert "apiFetch('/night_volume'" in js
    assert "method: 'POST'" in js or 'method: "POST"' in js
    assert "synced · live" in js


def test_topbar_has_schedule_calendar(client):
    html = client.get("/glance").text
    assert 'data-testid="topbar-schedule"' in html
    assert 'data-testid="schedule-modal"' in html
    assert "openSchedule" in html
    assert 'aria-label="Schedule"' in html


def test_modes_rail_has_schedule_card(client):
    html = client.get("/glance").text
    assert 'data-testid="modes-schedule"' in html
    assert 'data-testid="modes-schedule-open"' in html
    assert 'data-testid="modes-schedule-now"' in html
    assert "loadScheduleSummary" in Path(
        "reachy_subconscious_expression_app/webui/static/glance_mode.js"
    ).read_text(encoding="utf-8")


def test_schedule_icon_active_on_schedule_page(client):
    t = client.get("/schedule").text
    assert 'data-testid="topbar-schedule"' in t
    assert "openSchedule()" in t


def test_glance_wake_listen_toggle(client):
    html = client.get("/glance").text
    assert 'data-testid="topbar-wake-listen"' in html
    assert 'data-testid="toggle-wakeword"' in html
    assert "setWakeListening" in html
    assert "toggleWakeListening" in html


def test_glance_webcam_sits_with_sfx_wake_object_toggles(client):
    html = client.get("/glance").text
    sfx = html.find('data-testid="toggle-sfx"')
    wake = html.find('data-testid="toggle-wakeword"')
    obj = html.find('data-testid="toggle-object-detection"')
    cam = html.find('data-testid="toggle-webcam"')
    assert min(sfx, wake, obj, cam) > 0
    assert sfx < wake < obj < cam
    # Mode pad is Sleep / Statue / Animated / Guard. Chat is a feature toggle.
    pad = html[html.find("modeHighlight('sleep')"):html.find('data-testid="toggle-sfx"')]
    assert "toggleCameraStream()" not in pad
    assert "toggle-webcam" not in pad
    assert 'data-testid="mode-chat"' not in pad
    assert "selectView('chat')" not in pad
    assert 'data-testid="toggle-chat"' in html
    chat = html.find('data-testid="toggle-chat"')
    sfx = html.find('data-testid="toggle-sfx"')
    assert 0 < chat < sfx
    for tid in ("toggle-chat", "toggle-sfx", "toggle-wakeword",
                "toggle-object-detection", "toggle-webcam"):
        start = html.find(f'data-testid="{tid}"')
        chunk = html[start:start + 2800]
        assert 'd="M2 2l20 20"' in chunk, tid
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text()
    assert "loadPadToggles" in js
    assert "/primitives/animation_audio" in js
    assert "reachy-detect-overlay" in js


def test_glance_big_buttons_have_icons(client):
    html = client.get("/glance").text
    for label in ("Sleep", "Statue", "Animated", "Guard", "Fire", "Preview",
                  "Reset head", "Stand straight", "Hang up"):
        assert f"hud-icon" in html
    assert html.count('class="hud-icon"') >= 20
    assert "btn--icon" in html
    assert 'data-testid="express-fire-btn"' in html
    fire = html[html.find('data-testid="express-fire-btn"'):html.find('data-testid="express-preview-btn"')]
    assert "hud-icon" in fire


def test_glance_puppet_moves_have_no_sfx_split(client):
    html = client.get("/glance").text
    start = html.find('data-testid="puppet-anim"')
    end = html.find('data-testid="express-fire-btn"')
    assert start != -1 and end != -1 and end > start
    anim = html[start:end]
    assert "(sfx off)" not in anim
    assert "♪" not in anim
    assert 'data-testid="express-filter-silent"' not in anim
    assert 'data-testid="express-filter-sound"' not in anim
    assert 'data-testid="express-filter-all"' not in anim
    assert 'data-testid="express-audio-meta"' not in anim
    assert 'data-testid="express-kind-emotion"' in anim
    assert 'data-testid="express-kind-dance"' in anim
    assert 'data-testid="express-catalog-filter"' in anim
    assert 'data-testid="express-catalog"' in html
    assert 'data-testid="express-preview-btn"' in html
    assert 'x-text="e.name"' in anim
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js").read_text()
    assert "listFilter === 'silent'" not in js
    assert "listFilter === 'sound'" not in js

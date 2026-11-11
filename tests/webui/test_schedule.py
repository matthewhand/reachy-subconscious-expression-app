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

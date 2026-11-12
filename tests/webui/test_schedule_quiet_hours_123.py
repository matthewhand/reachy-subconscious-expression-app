"""Issue #123 — Schedule quiet-hours band persists to night-volume store.

Contract tests on schedule.js plus an in-process POST round-trip that
matches the Apply body (start/end only — never overwrite volume_pct).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.audio import night_volume as nv
from reachy_subconscious_expression_app.webui import server

JS = Path("reachy_subconscious_expression_app/webui/static/schedule.js")
EDITOR = Path("reachy_subconscious_expression_app/webui/templates/_schedule_editor.html")


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def nv_isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)


def _js() -> str:
    return JS.read_text(encoding="utf-8")


def test_schedule_js_apply_omits_volume_pct():
    """Apply must not send volume_pct (merge keeps the Settings value)."""
    js = _js()
    apply_idx = js.find("rh-apply")
    assert apply_idx != -1
    chunk = js[apply_idx:apply_idx + 1800]
    assert "volume_pct" not in chunk, (
        "Apply body must omit volume_pct so a Schedule save cannot clobber "
        "the night level chosen in Settings"
    )
    assert "enabled: true" in chunk or "enabled:true" in chunk
    assert "start:" in chunk and "end:" in chunk


def test_schedule_js_apply_uses_quiet_hours_band():
    js = _js()
    assert "state.sleep" in js
    # curWindow (or equivalent) reads the single Sleep (quiet) lane.
    chunk = js[js.find("curWindow"):js.find("curWindow") + 400]
    assert "sleep" in chunk
    assert "state.quiet" not in js


def test_schedule_js_hydrates_quiet_band_from_live_store():
    js = _js()
    assert "windowToSegs" in js or "window_to_segs" in js
    assert "state.sleep" in js
    assert "loadLive" in js
    # After GET /night_volume the Sleep (quiet) lane is painted from start/end.
    assert "applyLiveWindow" in js or "windowToSegs" in js


def test_schedule_js_derived_quiet_hours_not_proposed():
    js = _js()
    assert "quiet_hours" in js
    assert "proposed: true" not in js or "quiet_hours: { proposed: true" not in js


def test_schedule_editor_copy_says_quiet_hours_are_live():
    html = EDITOR.read_text(encoding="utf-8")
    assert "Sleep (quiet)" in html
    assert "night-volume" in html.lower() or "night volume" in html.lower()


def test_schedule_apply_shape_preserves_volume_pct(client, nv_isolated):
    nv.set_config(enabled=True, start="22:00", end="07:00", volume_pct=11)
    r = client.post("/night_volume", json={
        "enabled": True, "start": "20:00", "end": "08:00",
    })
    assert r.status_code == 200 and r.json()["ok"] is True
    got = client.get("/night_volume").json()
    assert got["start"] == "20:00" and got["end"] == "08:00"
    assert got["volume_pct"] == 11


def test_settings_and_schedule_share_the_same_window(client, nv_isolated):
    nv.set_config(enabled=True, start="20:15", end="06:30", volume_pct=8)
    got = client.get("/night_volume").json()
    assert got["start"] == "20:15" and got["end"] == "06:30"
    assert got["volume_pct"] == 8
    page = client.get("/schedule")
    assert page.status_code == 200
    assert "/static/schedule.js" in page.text

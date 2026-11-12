"""Issue #103 — Camera pane QA: tracking knobs, gate stats, short copy.

TDD: these fail on the #102 dashboard until tracking always resolves,
guardian stage-1 stats (or a clear n/a) reach /debug/camera_dash, and
the footer / CSS no longer clip the Slack row.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import chat_tracking as ct
from reachy_subconscious_expression_app.core import live_contracts, user_settings as us
from reachy_subconscious_expression_app.webui import camera_dash as cd
from reachy_subconscious_expression_app.webui import server

WS_JS = Path("reachy_subconscious_expression_app/webui/static/workspace.js")
WS_CSS = Path("reachy_subconscious_expression_app/webui/static/workspace.css")


@pytest.fixture
def client():
    return TestClient(server.app)


def _clear_track_env(monkeypatch):
    for env in (
        "REACHY_TRACK_FINE_BAND_DEG",
        "REACHY_TRACK_TORSO_SHARE",
        "REACHY_TRACK_TORSO_SPEED_DEG",
        "REACHY_TRACK_HEAD_RECENTER_DEG",
    ):
        monkeypatch.delenv(env, raising=False)


def test_tracking_knobs_always_resolve_defaults(monkeypatch):
    _clear_track_env(monkeypatch)
    got = cd.tracking_knobs()
    assert got is not None
    assert got["track_fine_band_deg"] == pytest.approx(ct.ChatTracker.HEAD_FINE_DEG)
    assert got["track_torso_share"] == pytest.approx(ct.DEFAULT_TORSO_SHARE)
    assert got["track_torso_speed_deg"] == pytest.approx(ct.DEFAULT_TORSO_SPEED_DEG)
    assert got["track_head_recenter_deg"] == pytest.approx(ct.DEFAULT_HEAD_RECENTER_DEG)


def test_tracking_knobs_honor_env_then_settings(monkeypatch):
    _clear_track_env(monkeypatch)
    monkeypatch.setenv("REACHY_TRACK_FINE_BAND_DEG", "12")
    monkeypatch.setenv("REACHY_TRACK_TORSO_SHARE", "0.5")
    got = cd.tracking_knobs()
    assert got["track_fine_band_deg"] == pytest.approx(12.0)
    assert got["track_torso_share"] == pytest.approx(0.5)
    us.set_value("track_fine_band_deg", 18)
    got = cd.tracking_knobs()
    assert got["track_fine_band_deg"] == pytest.approx(18.0)


def test_debug_camera_dash_tracking_is_never_null(client, monkeypatch):
    _clear_track_env(monkeypatch)
    r = client.get("/debug/camera_dash")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tracking"] is not None
    assert set(body["tracking"]) >= {
        "track_fine_band_deg", "track_torso_share",
        "track_torso_speed_deg", "track_head_recenter_deg",
    }
    blob = json.dumps(body).lower()
    assert "jpeg" not in blob and "base64" not in blob
    assert "/home/" not in blob and "xoxb" not in blob
    assert "192.168" not in blob and "10.0." not in blob


def test_wave_metrics_from_in_process_guardian(monkeypatch):
    monkeypatch.delenv("REACHY_WAVE_STATS_FILE", raising=False)
    monkeypatch.setattr(cd, "_live_wave_stats", lambda: {
        "stage1_ticks": 8, "stage1_motion": 2, "pose_runs": 2, "diff_skips": 6,
        "stage1_diff_mean": 0.01, "stage1_diff_max": 0.04, "stage1_thresh": 0.02,
        "settle": False, "reseed": False,
    })
    wave = cd.wave_metrics({}, parked=False)
    assert wave["stage1_ticks"] == 8
    assert wave["pose_runs"] == 2
    assert wave["diff_skips"] == 6
    assert wave["skip_pct"] == 75.0


def test_wave_metrics_empty_is_explicit_na(monkeypatch):
    monkeypatch.delenv("REACHY_WAVE_STATS_FILE", raising=False)
    monkeypatch.setattr(cd, "_live_wave_stats", lambda: None)
    wave = cd.wave_metrics({}, parked=False)
    assert wave["stage1_ticks"] is None
    assert wave["skip_pct"] is None
    assert wave.get("available") is False


def test_workspace_js_shows_na_and_short_footer():
    js = WS_JS.read_text(encoding="utf-8")
    assert "cam-gate-na" in js
    assert "n/a" in js
    assert "Live view off" in js
    assert "Live view is off — it starts only when you ask" not in js
    assert "data-testid=\"cam-track\"" in js
    css = WS_CSS.read_text(encoding="utf-8")
    assert "max-height:42%" not in css
    assert "camwrap" in css and "flex-direction:column" in css
    assert "[data-theme=light] .camfoot .btn" in css


def test_rest_route_still_untouched(client, monkeypatch):
    written: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True)
    r = client.post("/statue_rest")
    assert r.status_code == 200 and r.json()["action"] == "statue_rest"
    assert written == [(live_contracts.VERB_STATUE_REST, None)]


def test_glance_and_lab_shells_untouched():
    glance = Path("reachy_subconscious_expression_app/webui/templates/glance.html")
    lab = Path("reachy_subconscious_expression_app/webui/routers/lab.py")
    assert glance.exists() and lab.exists()
    js = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js")
    assert "/debug/camera_dash" not in js.read_text(encoding="utf-8")


def test_live_wave_stats_reads_registered_guardian(monkeypatch):
    snap = {
        "stage1_ticks": 4, "stage1_motion": 1, "pose_runs": 1, "diff_skips": 3,
        "stage1_diff_mean": 0.02, "stage1_diff_max": 0.05, "stage1_thresh": 0.02,
        "settle": False, "reseed": False, "skip_pct": 75.0,
    }
    fake = SimpleNamespace(wave_dash_snapshot=lambda: snap)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.live_guardian",
        lambda: fake)
    got = cd._live_wave_stats()
    assert got["stage1_ticks"] == 4
    assert got["skip_pct"] == 75.0

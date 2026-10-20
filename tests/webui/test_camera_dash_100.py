"""Issue #100 — camera dashboard snapshot + /workspace Camera pane rendering."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.guardian import statue_peek
from reachy_subconscious_expression_app.webui import camera_dash as cd
from reachy_subconscious_expression_app.webui import server

WS_JS = Path("reachy_subconscious_expression_app/webui/static/workspace.js")
WS_CSS = Path("reachy_subconscious_expression_app/webui/static/workspace.css")


@pytest.fixture
def client():
    return TestClient(server.app)


def test_mode_labels_cover_required_states():
    assert cd.mode_of({"state": "SLEEPING"}, None)["label"] == "Sleep"
    locked = cd.mode_of({"state": "SLEEPING", "sleep_locked": True}, None)
    assert locked["key"] == "sleep_locked" and locked["label"] == "Sleep · lock"
    rest = cd.mode_of({"state": "IDLE"}, {"motors_at_rest": True})
    assert rest["key"] == "statue_rest" and rest["label"] == "Rest"
    assert rest["torque"] == "off"
    statue = cd.mode_of({"state": "IDLE"}, {"motors_at_rest": False})
    assert statue["key"] == "statue" and statue["label"] == "Statue"
    assert statue["torque"] == "on"
    chat = cd.mode_of({"state": "LISTENING"}, {"motors_at_rest": False})
    assert chat["label"] == "Chat"
    guard = cd.mode_of({"state": "IDLE", "guard_mode_engaged": True},
                       {"motors_at_rest": False})
    assert guard["label"] == "Guard"
    estop = cd.mode_of({"state": "IDLE", "motor_estop": True},
                       {"motors_at_rest": True})
    assert estop["label"] == "E-stop" and estop["torque"] == "estop"
    assert estop["rest_ok"] is False
    assert locked["rest_ok"] is False
    assert rest["rest_ok"] is True
    assert locked["motion_parked"] is True
    assert rest["motion_parked"] is False


def test_peek_metrics_are_numbers_only(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE",
                       str(tmp_path / "view.json"))
    frame = np.zeros((40, 60, 3), dtype=np.uint8)
    frame[24:, :, :] = 80
    statue_peek.write_peek_view(statue_peek.analyze_peek_view(frame))
    peek = cd.peek_metrics()
    assert peek["yaw_deg"] == pytest.approx(statue_peek.DEFAULT_YAW_DEG)
    assert peek["pitch_deg"] == pytest.approx(statue_peek.DEFAULT_PITCH_DEG)
    assert peek["roll_deg"] == pytest.approx(statue_peek.DEFAULT_ROLL_DEG)
    assert peek["occluded"] is True
    assert isinstance(peek["bottom_uniformity"], float)
    blob = json.dumps(peek).lower()
    assert "jpeg" not in blob and "image" not in blob and "base64" not in blob


def test_wave_counters_skip_pct_and_knobs(tmp_path, monkeypatch):
    stats = tmp_path / "wave.json"
    stats.write_text(json.dumps({
        "stage1_ticks": 12, "stage1_motion": 2, "pose_runs": 3,
        "diff_skips": 9, "stage1_diff_mean": 0.01, "stage1_diff_max": 0.04,
        "stage1_thresh": 0.02, "settle": True, "reseed": False,
    }))
    monkeypatch.setenv("REACHY_WAVE_STATS_FILE", str(stats))
    wave = cd.wave_metrics({}, parked=False)
    assert wave["stage1_ticks"] == 12
    assert wave["stage1_motion"] == 2
    assert wave["pose_runs"] == 3
    assert wave["diff_skips"] == 9
    assert wave["skip_pct"] == 75.0
    assert wave["stage1_diff_mean"] == pytest.approx(0.01)
    assert wave["stage1_diff_max"] == pytest.approx(0.04)
    assert wave["stage1_thresh"] == pytest.approx(0.02)
    assert wave["settle"] is True and wave["reseed"] is False
    assert wave["parked"] is False
    assert set(wave["knobs"]) == {
        "wave_diff_thresh", "wave_settle_s", "wave_reseed_s"}
    parked = cd.wave_metrics({}, parked=True)
    assert parked["parked"] is True


def test_tracking_knobs_resolve_defaults_and_env(monkeypatch):
    monkeypatch.delenv("REACHY_TRACK_FINE_BAND_DEG", raising=False)
    monkeypatch.delenv("REACHY_TRACK_TORSO_SHARE", raising=False)
    monkeypatch.delenv("REACHY_TRACK_TORSO_SPEED_DEG", raising=False)
    monkeypatch.delenv("REACHY_TRACK_HEAD_RECENTER_DEG", raising=False)
    got = cd.tracking_knobs()
    assert got["track_fine_band_deg"] == 20.0
    assert got["track_torso_share"] == 1.0
    monkeypatch.setenv("REACHY_TRACK_FINE_BAND_DEG", "20")
    monkeypatch.setenv("REACHY_TRACK_TORSO_SHARE", "1")
    got = cd.tracking_knobs()
    assert got["track_fine_band_deg"] == 20.0
    assert got["track_torso_share"] == 1.0


def test_slack_images_status_has_no_secrets(monkeypatch):
    slack = cd.slack_images()
    assert slack["images"] in ("on", "off")
    assert slack["pending"] is True
    blob = json.dumps(slack).lower()
    assert "xoxb" not in blob and "token" not in blob
    assert "channel" not in blob and "10.0." not in blob
    assert "192.168" not in blob


def test_debug_camera_dash_route_shape(client, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE",
                       str(tmp_path / "missing.json"))
    monkeypatch.setenv("REACHY_WAVE_STATS_FILE", str(tmp_path / "wave.json"))
    (tmp_path / "wave.json").write_text(json.dumps({
        "stage1_ticks": 4, "stage1_motion": 1, "pose_runs": 1, "diff_skips": 3,
    }))
    r = client.get("/debug/camera_dash")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) >= {"mode", "peek", "wave", "tracking", "slack"}
    assert body["mode"]["label"]
    assert "yaw_deg" in body["peek"]
    assert "wave_diff_thresh" in body["wave"]["knobs"]
    blob = json.dumps(body).lower()
    assert "jpeg" not in blob and "base64" not in blob
    assert "xoxb" not in blob and "/home/" not in blob


def test_workspace_js_renders_dash_and_rest():
    js = WS_JS.read_text(encoding="utf-8")
    assert "data-testid=\"cam-dash\"" in js
    assert "data-testid=\"cam-peek\"" in js
    assert "data-testid=\"cam-gate\"" in js
    assert "data-testid=\"cam-slack\"" in js
    assert "'mode:rest'" in js
    assert "/statue_rest" in js
    assert "/debug/camera_dash" in js
    assert "Sleep parks motion" in js
    assert "cam-placeholder" in js
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".camdash" in css
    assert "overflow-x:hidden" in css or "overflow:auto" in css


def test_rest_route_untouched_still_writes_verb(client, monkeypatch):
    written: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True)
    r = client.post("/statue_rest")
    assert r.status_code == 200 and r.json()["action"] == "statue_rest"
    assert written == [(live_contracts.VERB_STATUE_REST, None)]

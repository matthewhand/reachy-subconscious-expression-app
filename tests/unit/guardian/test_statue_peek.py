"""Issue #89 — Statue peek pose defaults, config hook, and occlusion check.

The peek pose is a sneaky look over the torso shroud so the cheap Statue
motion pass and wave detection can see the room after torque release.
These tests pin the defaults, the env/user-setting overlay, and the
read-only occlusion heuristic (no images are stored).
"""
from __future__ import annotations

import json

import numpy as np
import pytest

from reachy_subconscious_expression_app.core import user_settings
from reachy_subconscious_expression_app.guardian import statue_peek


def test_default_peek_pose_is_side_tilted_and_raised():
    pose = statue_peek.peek_pose()
    assert pose.yaw_deg == pytest.approx(statue_peek.DEFAULT_YAW_DEG)
    assert pose.pitch_deg == pytest.approx(statue_peek.DEFAULT_PITCH_DEG)
    assert pose.roll_deg == pytest.approx(statue_peek.DEFAULT_ROLL_DEG)
    assert pose.ease_s >= 0.3
    assert pose.hold_s > 0
    # create_head_pose: negative pitch looks up (clears the shroud after sag).
    assert pose.pitch_deg < 0
    # Side-tilted: yaw and roll share a sign so the head leans over the rim.
    assert pose.yaw_deg * pose.roll_deg > 0
    assert abs(pose.yaw_deg) >= 25
    assert abs(pose.roll_deg) >= 12


def test_env_and_user_settings_override_peek_pose(monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_PEEK_YAW_DEG", "24")
    monkeypatch.setenv("REACHY_STATUE_PEEK_PITCH_DEG", "-12")
    monkeypatch.setenv("REACHY_STATUE_PEEK_ROLL_DEG", "10")
    monkeypatch.setenv("REACHY_STATUE_PEEK_EASE_S", "0.5")
    monkeypatch.setenv("REACHY_STATUE_PEEK_HOLD_S", "0.2")
    pose = statue_peek.peek_pose()
    assert (pose.yaw_deg, pose.pitch_deg, pose.roll_deg) == (24.0, -12.0, 10.0)
    assert pose.ease_s == pytest.approx(0.5)
    assert pose.hold_s == pytest.approx(0.2)

    user_settings.set_value("statue_peek_yaw_deg", 36)
    user_settings.set_value("statue_peek_pitch_deg", -22)
    user_settings.set_value("statue_peek_roll_deg", 18)
    pose = statue_peek.peek_pose()
    assert pose.yaw_deg == 36.0
    assert pose.pitch_deg == -22.0
    assert pose.roll_deg == 18.0


def test_peek_values_are_clamped():
    pose = statue_peek.coerce_peek_pose(
        yaw_deg=999, pitch_deg=-999, roll_deg=999, ease_s=0.01, hold_s=9)
    assert abs(pose.yaw_deg) <= 40
    assert abs(pose.pitch_deg) <= 40
    assert abs(pose.roll_deg) <= 40
    assert pose.ease_s >= 0.3
    assert pose.hold_s <= 1.0


def test_bottom_uniform_band_is_occluded():
    frame = np.random.randint(40, 220, (80, 120, 3), dtype=np.uint8)
    frame[50:, :, :] = 90
    report = statue_peek.analyze_peek_view(frame)
    assert report["occluded"] is True
    assert report["bottom_uniformity"] >= 0.5
    assert "image" not in report and "jpeg" not in report


def test_busy_room_bottom_is_not_occluded():
    rng = np.random.default_rng(0)
    frame = rng.integers(0, 255, (80, 120, 3), dtype=np.uint8)
    report = statue_peek.analyze_peek_view(frame)
    assert report["occluded"] is False


def test_peek_view_roundtrip_is_metrics_only(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE", str(tmp_path / "view.json"))
    report = {"occluded": False, "bottom_uniformity": 0.11, "ts": 1.0}
    assert statue_peek.write_peek_view(report) is True
    got = statue_peek.read_peek_view()
    assert got["occluded"] is False
    assert got["bottom_uniformity"] == pytest.approx(0.11)
    raw = json.loads((tmp_path / "view.json").read_text())
    blob = json.dumps(raw).lower()
    assert "jpeg" not in blob and "image" not in blob and "base64" not in blob

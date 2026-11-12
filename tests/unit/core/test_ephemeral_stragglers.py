"""Newly registered ephemeral paths (conv-alive, active detection)."""

from __future__ import annotations

from reachy_subconscious_expression_app.core.ephemeral_paths import (
    path_for,
    default_for,
    known_names,
    env_for,
)


def test_voice_path_registered():
    assert "voice_path" in known_names()
    assert str(default_for("voice_path")) == "/tmp/reachy-voice-path.json"
    assert env_for("voice_path") == "REACHY_VOICE_PATH_FILE"


def test_conv_alive_registered():
    assert "conv_alive" in known_names()
    assert str(default_for("conv_alive")) == "/tmp/reachy-conv-alive"
    assert env_for("conv_alive") == "REACHY_CONV_ALIVE_FILE"


def test_active_detection_registered():
    assert "active_last_detection_json" in known_names()
    assert "active_last_detection_jpg" in known_names()
    assert str(default_for("active_last_detection_json")).endswith(
        "active_last_detection.json"
    )
    assert str(default_for("active_last_detection_jpg")).endswith(
        "active_last_detection.jpg"
    )


def test_rtsp_paths_registered():
    assert "rtsp_pid" in known_names()
    assert "rtsp_fps" in known_names()
    assert str(default_for("rtsp_pid")).endswith("reachy-rtsp.pid")
    assert str(default_for("rtsp_fps")).endswith("reachy-rtsp-fps")
    assert env_for("rtsp_fps") == "REACHY_RTSP_FPS_FILE"


def test_look_at_paths_registered():
    assert "look_at_request" in known_names()
    assert "look_at_result" in known_names()
    assert str(default_for("look_at_request")).endswith("look-at-request.json")
    assert str(default_for("look_at_result")).endswith("look-at-result.json")


def test_env_override_conv_alive(monkeypatch, tmp_path):
    p = tmp_path / "alive"
    monkeypatch.setenv("REACHY_CONV_ALIVE_FILE", str(p))
    assert path_for("conv_alive") == p

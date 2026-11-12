"""#208: optional camera pause while a chat runs (REACHY_CHAT_CAMERA_PAUSE)."""
from __future__ import annotations

import types

import pytest

from reachy_subconscious_expression_app.behaviours import chat_camera_pause as ccp
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian


def test_flag_is_off_by_default_and_strict(monkeypatch):
    monkeypatch.delenv(ccp.ENV, raising=False)
    assert ccp.enabled() is False
    monkeypatch.setenv(ccp.ENV, "1")
    assert ccp.enabled() is True
    monkeypatch.setenv(ccp.ENV, "0")
    assert ccp.enabled() is False
    monkeypatch.setenv(ccp.ENV, "yes-please")
    with pytest.raises(ValueError):
        ccp.enabled()


def _guardian(chat: bool):
    g = Guardian.__new__(Guardian)
    g.conscious = types.SimpleNamespace(is_active=lambda: chat)
    g._guard_mode_active = False
    calls = {"grab": 0, "pause": 0, "jpeg": 0}

    def grab():
        calls["grab"] += 1
        return None, 0, 0

    g._chat_track_grab = grab
    g._grab_live_jpeg = lambda: calls.__setitem__("jpeg", calls["jpeg"] + 1) or None
    g._tracker = types.SimpleNamespace(
        pause=lambda now, actual=None: calls.__setitem__("pause", calls["pause"] + 1))
    return g, calls


def test_chat_track_pulls_no_frame_while_chat_and_flag_on(monkeypatch):
    monkeypatch.setenv(ccp.ENV, "1")
    g, calls = _guardian(chat=True)
    assert g._chat_track_tick(now=1.0) == "camera-paused"
    assert calls["grab"] == 0 and calls["pause"] == 1


def test_camera_resumes_when_chat_ends(monkeypatch):
    monkeypatch.setenv(ccp.ENV, "1")
    g, _ = _guardian(chat=False)
    assert g._camera_paused_for_chat() is False


def test_flag_off_keeps_camera_during_chat(monkeypatch):
    monkeypatch.setenv(ccp.ENV, "0")
    g, _ = _guardian(chat=True)
    assert g._camera_paused_for_chat() is False


def test_live_stream_refresh_skips_grab_while_paused(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.behaviours import camera_stream
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    monkeypatch.setenv(ccp.ENV, "1")
    g, calls = _guardian(chat=True)
    g._reconcile_camera_stream()
    assert calls["jpeg"] == 0

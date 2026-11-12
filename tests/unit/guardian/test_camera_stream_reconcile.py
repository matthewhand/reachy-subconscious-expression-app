"""Guardian keeps publishing camera frames while the stream toggle is on."""

from __future__ import annotations

from reachy_subconscious_expression_app.behaviours import camera_stream
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian


def test_reconcile_publishes_jpeg_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    frame_path = tmp_path / "frame.jpg"
    monkeypatch.setattr(live_contracts, "camera_frame_file", lambda: frame_path)
    written = {}

    def _write(jpeg):
        written["bytes"] = jpeg
        frame_path.write_bytes(jpeg)
        return True

    monkeypatch.setattr(live_contracts, "write_camera_frame", _write)
    g = Guardian.__new__(Guardian)
    g._guard_mode_active = False
    g._grab_live_jpeg = lambda: b"\xff\xd8fakejpeg"
    g._reconcile_camera_stream()
    assert written["bytes"] == b"\xff\xd8fakejpeg"


def test_reconcile_skips_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(False)
    called = {"n": 0}
    g = Guardian.__new__(Guardian)
    g._guard_mode_active = False
    g._grab_live_jpeg = lambda: called.__setitem__("n", called["n"] + 1) or b"x"
    g._reconcile_camera_stream()
    assert called["n"] == 0


def test_capture_verb_skipped_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    camera_stream.set_enabled(False)
    called = {"n": 0}
    g = Guardian.__new__(Guardian)
    g._grab_live_jpeg = lambda: called.__setitem__("n", called["n"] + 1) or b"x"
    g._handle_capture_verb()
    assert called["n"] == 0


def test_capture_verb_grabs_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    written = {}

    def _write(jpeg):
        written["bytes"] = jpeg
        return True

    monkeypatch.setattr(live_contracts, "write_camera_frame", _write)
    g = Guardian.__new__(Guardian)
    g._grab_live_jpeg = lambda: b"\xff\xd8frame"
    g._handle_capture_verb()
    assert written.get("bytes") == b"\xff\xd8frame"


def test_reconcile_skips_when_guard_owns_camera(tmp_path, monkeypatch):
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(camera_stream, "ensure_publisher", lambda: None)
    camera_stream.set_enabled(True)
    called = {"n": 0}
    g = Guardian.__new__(Guardian)
    g._guard_mode_active = True
    g._grab_live_jpeg = lambda: called.__setitem__("n", called["n"] + 1) or b"x"
    g._reconcile_camera_stream()
    assert called["n"] == 0

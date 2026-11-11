"""Contract tests for M86 — the Guard-mode camera stream + status endpoints.

The Guard view re-streams the guardian's published camera JPEGs as MJPEG,
but ONLY while guard mode is engaged. The privacy gate is the whole point
of the feature, so these tests pin it down hard:

* guard OFF  -> ``GET /guard/stream`` returns 403 and NO frame bytes leak
  (the frame generator is never even opened).
* guard ON   -> the response is a ``multipart/x-mixed-replace`` stream that
  actually yields the published JPEG bytes.
* ``GET /guard/status`` mirrors the live ``guard_mode_engaged`` flag.

Hermetic by construction: there is no real camera and no real guardian.
We monkeypatch ``server.live_contracts.read_guardian_state`` and
``read_camera_frame`` directly, so nothing ever touches the real
``/tmp/reachy-guardian-*`` / ``/tmp/reachy-camera-frame.jpg`` paths.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


# A tiny stand-in JPEG payload. Content is opaque to the stream (it just
# re-frames raw bytes), so any recognisable marker works.
FAKE_JPEG = b"\xff\xd8\xff\xe0FAKEJPEGBYTES\xff\xd9"


def _state(engaged: bool, *, locked_on: bool = False,
           tracked_label: str | None = None,
           body_yaw: float | None = None,
           yaw_extent: float | None = None) -> dict:
    """A minimal guardian-state dict as ``read_guardian_state`` would return."""
    return {
        "state": "IDLE",
        "wake_word_armed": True,
        "guard_mode_engaged": engaged,
        "guard_locked_on": locked_on,
        "guard_tracked_label": tracked_label,
        "guard_body_yaw": body_yaw,
        "guard_yaw_extent": yaw_extent,
        "since_ts": 0.0,
        # Fresh heartbeat: a stale file now reads as offline (issue #56, C6).
        "updated_at": time.time(),
    }


# ---- privacy gate: guard OFF -------------------------------------------

def test_stream_403_when_guard_off(client, monkeypatch):
    """Guard mode off -> 403 JSON, and the frame reader is NEVER called, so
    no camera bytes can leak."""
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state", lambda *a, **k: _state(False))

    called = {"frames": 0}

    def _no_read(*a, **k):
        called["frames"] += 1
        return FAKE_JPEG

    monkeypatch.setattr(server.live_contracts, "read_camera_frame", _no_read)

    r = client.get("/guard/stream")
    assert r.status_code == 403
    body = r.json()
    assert body == {"ok": False, "error": "guard mode not engaged"}
    # The whole point: no frame bytes were ever read/emitted.
    assert called["frames"] == 0
    assert FAKE_JPEG not in r.content


def test_stream_403_when_guardian_state_missing(client, monkeypatch):
    """No guardian-state file at all (guardian offline) -> fail closed (403),
    same as explicitly-disengaged."""
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state", lambda *a, **k: None)
    monkeypatch.setattr(
        server.live_contracts, "read_camera_frame", lambda *a, **k: FAKE_JPEG)

    r = client.get("/guard/stream")
    assert r.status_code == 403
    assert r.json()["error"] == "guard mode not engaged"


# ---- guard ON: the stream yields the frame -----------------------------

def test_stream_yields_frame_when_guard_on(client, monkeypatch):
    """Guard mode on + a published frame -> a 200 multipart stream that
    actually contains the JPEG bytes.

    The frame generator re-checks guard mode every loop; we let it read
    "engaged" for the first check (so it emits one frame) and then "off"
    so the generator BREAKS and the stream ends — proving both the happy
    path and that a disengage kills an in-flight stream.
    """
    # First call (the endpoint's pre-flight gate) + second call (first loop
    # iteration) report engaged; everything after reports disengaged so the
    # generator terminates after emitting exactly one frame.
    seq = iter([_state(True), _state(True)])

    def _read_state(*a, **k):
        try:
            return next(seq)
        except StopIteration:
            return _state(False)

    monkeypatch.setattr(server.live_contracts, "read_guardian_state", _read_state)
    monkeypatch.setattr(
        server.live_contracts, "read_camera_frame", lambda *a, **k: FAKE_JPEG)

    with client.stream("GET", "/guard/stream") as r:
        assert r.status_code == 200
        ctype = r.headers["content-type"]
        assert ctype.startswith("multipart/x-mixed-replace")
        assert "boundary=" in ctype
        # Drain the (now-bounded) stream and confirm the JPEG made it through.
        payload = b"".join(r.iter_bytes())

    assert FAKE_JPEG in payload
    assert b"Content-Type: image/jpeg" in payload
    assert server._GUARD_STREAM_BOUNDARY.encode("ascii") in payload


def test_stream_skips_when_no_frame_yet(client, monkeypatch):
    """Guard on but no frame published yet (read_camera_frame -> None): the
    200 stream opens but emits no JPEG part before guard disengages."""
    seq = iter([_state(True), _state(True)])

    def _read_state(*a, **k):
        try:
            return next(seq)
        except StopIteration:
            return _state(False)

    monkeypatch.setattr(server.live_contracts, "read_guardian_state", _read_state)
    monkeypatch.setattr(
        server.live_contracts, "read_camera_frame", lambda *a, **k: None)

    with client.stream("GET", "/guard/stream") as r:
        assert r.status_code == 200
        payload = b"".join(r.iter_bytes())

    # No frame was available, so nothing was emitted before the stream ended.
    assert payload == b""


# ---- /guard/status ------------------------------------------------------

def test_status_reflects_engaged_true(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state", lambda *a, **k: _state(True))
    r = client.get("/guard/status")
    assert r.status_code == 200
    assert r.json() == {
        "guard_mode_engaged": True, "locked_on": False, "tracked_label": None,
        "body_yaw": None, "yaw_extent": None, "patrol_enabled": True,
        "head_pitch": None, "label_blacklist": ["cat"]}


def test_status_reflects_engaged_false(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state", lambda *a, **k: _state(False))
    r = client.get("/guard/status")
    assert r.status_code == 200
    assert r.json() == {
        "guard_mode_engaged": False, "locked_on": False, "tracked_label": None,
        "body_yaw": None, "yaw_extent": None, "patrol_enabled": True,
        "head_pitch": None, "label_blacklist": ["cat"]}


def test_status_false_when_state_missing(client, monkeypatch):
    """Missing guardian-state file -> status reports not-engaged (fail closed)."""
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state", lambda *a, **k: None)
    r = client.get("/guard/status")
    assert r.status_code == 200
    assert r.json() == {
        "guard_mode_engaged": False, "locked_on": False, "tracked_label": None,
        "body_yaw": None, "yaw_extent": None, "patrol_enabled": True,
        "head_pitch": None, "label_blacklist": ["cat"]}


def test_status_false_when_flag_absent(client, monkeypatch):
    """A pre-M86 state dict with no ``guard_mode_engaged`` key reads back as
    not-engaged (the live_contracts reader setdefaults it, but the WebUI must
    also treat a missing/false flag as not-engaged)."""
    monkeypatch.setattr(
        server.live_contracts,
        "read_guardian_state",
        lambda *a, **k: {"state": "IDLE", "wake_word_armed": True},
    )
    r = client.get("/guard/status")
    assert r.status_code == 200
    assert r.json() == {
        "guard_mode_engaged": False, "locked_on": False, "tracked_label": None,
        "body_yaw": None, "yaw_extent": None, "patrol_enabled": True,
        "head_pitch": None, "label_blacklist": ["cat"]}


# ---- /guard/status lock-on badge ---------------------------------------

def test_status_reports_lockon_with_label(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state",
        lambda *a, **k: _state(True, locked_on=True, tracked_label="person"))
    r = client.get("/guard/status")
    assert r.status_code == 200
    assert r.json() == {
        "guard_mode_engaged": True, "locked_on": True, "tracked_label": "person",
        "body_yaw": None, "yaw_extent": None, "patrol_enabled": True,
        "head_pitch": None, "label_blacklist": ["cat"]}


def test_status_lockon_without_label(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state",
        lambda *a, **k: _state(True, locked_on=True, tracked_label=None))
    r = client.get("/guard/status")
    assert r.json()["locked_on"] is True
    assert r.json()["tracked_label"] is None


def test_status_lockon_false_when_not_tracking(client, monkeypatch):
    # Engaged but not tracking -> no lock-on, label suppressed even if stale.
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state",
        lambda *a, **k: _state(True, locked_on=False, tracked_label="ghost"))
    r = client.get("/guard/status")
    assert r.json()["locked_on"] is False
    assert r.json()["tracked_label"] is None


def test_status_lockon_false_when_state_missing(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state", lambda *a, **k: None)
    r = client.get("/guard/status")
    assert r.json()["locked_on"] is False
    assert r.json()["tracked_label"] is None


# ---- /guard/status angle-slider position -------------------------------

def test_status_reports_body_yaw_and_extent(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state",
        lambda *a, **k: _state(True, body_yaw=0.12, yaw_extent=0.59))
    r = client.get("/guard/status")
    body = r.json()
    assert body["body_yaw"] == pytest.approx(0.12)
    assert body["yaw_extent"] == pytest.approx(0.59)


def test_status_position_none_when_unknown(client, monkeypatch):
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state",
        lambda *a, **k: _state(True))
    r = client.get("/guard/status")
    assert r.json()["body_yaw"] is None
    assert r.json()["yaw_extent"] is None


def test_status_position_ignores_non_numeric(client, monkeypatch):
    # A junk (non-numeric) yaw must read back as unknown, not crash the route.
    monkeypatch.setattr(
        server.live_contracts, "read_guardian_state",
        lambda *a, **k: _state(True, body_yaw="oops", yaw_extent=0.5))
    r = client.get("/guard/status")
    assert r.json()["body_yaw"] is None
    assert r.json()["yaw_extent"] == pytest.approx(0.5)

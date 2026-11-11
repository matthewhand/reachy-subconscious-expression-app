"""Reboot whine — /state must not claim "motors at rest" when it can't know.

After a reboot the daemon energises the motors on start; the old aggregator
defaulted ``motors_at_rest`` to True when the motor-state file was missing,
so the UI said "resting" while the robot held torque and whined.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import daemon_motors
from reachy_subconscious_expression_app.subconscious import motor_state as ms
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "ms.json"))
    server._daemon_mode_cache.update(ts=0.0, mode=None)
    yield TestClient(server.app)
    server._daemon_mode_cache.update(ts=0.0, mode=None)


def _sub(client):
    r = client.get("/state")
    assert r.status_code == 200
    return r.json()["subconscious"]


def _write(tmp_path, **kw):
    rec = {"ts": 1.0, "current_primitive": None, "kind": None,
           "started_at": None, "duration_s": None, "motors_at_rest": True,
           "queue_depth": 0, "completed_count": 0, "last_completed_at": None}
    rec.update(kw)
    (tmp_path / "ms.json").write_text(json.dumps(rec))


def test_missing_motor_state_file_reports_unknown(client):
    sub = _sub(client)
    assert sub["motors_at_rest"] is None
    assert sub["motors_rest_source"] is None


def test_previous_boot_record_reports_unknown(client, tmp_path):
    _write(tmp_path, boot_id="some-other-boot", pid=os.getpid())
    assert _sub(client)["motors_at_rest"] is None


def test_dead_writer_record_reports_unknown(client, tmp_path):
    _write(tmp_path, boot_id=ms._BOOT_ID, pid=2 ** 22 + 12345)
    assert _sub(client)["motors_at_rest"] is None


def test_live_writer_record_is_trusted(client, tmp_path):
    _write(tmp_path, boot_id=ms._BOOT_ID, pid=os.getpid(), motors_at_rest=True)
    sub = _sub(client)
    assert sub["motors_at_rest"] is True
    assert sub["motors_rest_source"] == "file"


@pytest.mark.parametrize("mode,expected", [
    ("disabled", True), ("enabled", False), ("gravity_compensation", False),
])
def test_daemon_mode_wins_over_the_file(client, tmp_path, monkeypatch,
                                        mode, expected):
    _write(tmp_path, boot_id=ms._BOOT_ID, pid=os.getpid(),
           motors_at_rest=not expected)
    monkeypatch.setattr(daemon_motors, "motor_mode", lambda **_k: mode)
    sub = _sub(client)
    assert sub["motors_at_rest"] is expected
    assert sub["motors_rest_source"] == "daemon"


def test_daemon_client_off_knob_never_calls_out(monkeypatch):
    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "off")
    assert daemon_motors.base_url() is None
    assert daemon_motors.motor_mode() is None
    assert daemon_motors.set_mode_disabled() is False


def test_glance_page_still_renders_with_unknown_rest(client):
    r = client.get("/glance")
    assert r.status_code == 200

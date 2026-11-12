"""Issue #89 — webui motors-off Statue request + read-only peek-view check."""
from __future__ import annotations

import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.guardian import statue_peek
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def verbs(monkeypatch):
    written: list[tuple[str, str | None]] = []

    def fake_write(verb, arg=None):
        written.append((verb, arg))
        return True

    monkeypatch.setattr(live_contracts, "write_guardian_request", fake_write)
    return written


def test_statue_rest_route_writes_verb(client, verbs):
    r = client.post("/statue_rest")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["action"] == "statue_rest"
    assert written_verbs(verbs) == [live_contracts.VERB_STATUE_REST]


def test_statue_rest_accepts_empty_body(client, verbs):
    r = client.post("/statue_rest", content=b"",
                    headers={"Content-Length": "0"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["reason"] == "webui"


def test_statue_rest_accepts_form_body(client, verbs):
    r = client.post("/statue_rest", data={"reason": "voice"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["reason"] == "voice"
    assert written_verbs(verbs) == [live_contracts.VERB_STATUE_REST]


def test_statue_rest_accepts_json_body(client, verbs):
    r = client.post("/statue_rest", json={"reason": "api"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["reason"] == "api"


def written_verbs(verbs):
    return [w[0] for w in verbs]


def test_statue_rest_refused_when_sleep_locked(client, verbs, monkeypatch):
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    sleep_lock.lock(reason="test")
    try:
        r = client.post("/statue_rest")
        assert r.status_code == 409
        body = r.json()
        assert body["ok"] is False
        assert "sleep lock" in body["error"]
        assert verbs == []
    finally:
        sleep_lock.unlock(reason="test")


def test_statue_rest_refused_when_estopped(client, verbs):
    estop_latch.latch(reason="test")
    r = client.post("/statue_rest")
    assert r.status_code == 409
    body = r.json()
    assert body["ok"] is False
    assert "e-stop" in body["error"]
    assert verbs == []
    estop_latch.clear(reason="test")


def test_motors_on_wake_statue_route_unchanged(client, verbs):
    r = client.post(
        "/wake", data={"reason": "statue", "conversation": "false",
                       "pad_view": "statue"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert verbs == [(live_contracts.VERB_WAKE, "statue")]


def test_debug_peek_view_reports_occlusion_without_images(client, tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE",
                       str(tmp_path / "view.json"))
    frame = np.zeros((40, 60, 3), dtype=np.uint8)
    frame[24:, :, :] = 80
    report = statue_peek.analyze_peek_view(frame)
    statue_peek.write_peek_view(report)
    r = client.get("/debug/statue_peek")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["occluded"] is True
    assert "pose" in body
    assert body["pose"]["yaw_deg"] == pytest.approx(statue_peek.DEFAULT_YAW_DEG)
    blob = json.dumps(body).lower()
    assert "jpeg" not in blob and "image" not in blob and "base64" not in blob


def test_debug_peek_view_analyzes_published_frame_readonly(
        client, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE",
                       str(tmp_path / "missing.json"))
    # Published file is NOT a JPEG: the route still returns pose + frame
    # info and never rewrites or echoes pixels.
    live_contracts.camera_frame_file().write_bytes(b"not-a-jpeg")
    r = client.get("/debug/statue_peek")
    assert r.status_code == 200
    body = r.json()
    assert "pose" in body
    assert "jpeg" not in json.dumps(body).lower()
    # The published file is still the original bytes — never rewritten.
    assert live_contracts.camera_frame_file().read_bytes() == b"not-a-jpeg"

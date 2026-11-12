"""Contract tests for the /antenna (antennas-follow-noise) toggle route.

GET reports the current state (default OFF); POST flips it (FAMILY tier). The
persistent toggle file is redirected to ``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import antenna
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(antenna, "HARD_DISABLE", False)


def test_get_default_off(client):
    r = client.get("/antenna")
    assert r.status_code == 200
    assert r.json() == {"enabled": False}


def test_post_enable_then_get(client):
    r = client.post("/antenna", json={"enabled": True})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/antenna").json() == {"enabled": True}


def test_post_disable(client):
    client.post("/antenna", json={"enabled": True})
    client.post("/antenna", json={"enabled": False})
    assert client.get("/antenna").json() == {"enabled": False}

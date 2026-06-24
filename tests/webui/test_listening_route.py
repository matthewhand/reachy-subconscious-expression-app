"""Contract tests for the /listening (wake-word mic master switch) route.

GET reports the current state (default ON); POST flips it (FAMILY tier). The
persistent file is redirected to ``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import listening
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")


def test_get_default_on(client):
    r = client.get("/listening")
    assert r.status_code == 200
    assert r.json() == {"enabled": True}


def test_post_disable_then_get(client):
    r = client.post("/listening", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/listening").json() == {"enabled": False}


def test_post_reenable(client):
    client.post("/listening", json={"enabled": False})
    client.post("/listening", json={"enabled": True})
    assert client.get("/listening").json() == {"enabled": True}

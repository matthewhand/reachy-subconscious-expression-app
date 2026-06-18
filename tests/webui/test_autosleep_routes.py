"""Contract tests for the /autosleep config routes.

GET reports the current config (default OFF); POST persists it (FAMILY tier) and
rejects a non-positive idle timeout. The persistent file is redirected to
``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import autosleep
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(autosleep, "AUTOSLEEP_FILE", tmp_path / "autosleep.json")


def test_get_default_off(client):
    r = client.get("/autosleep")
    assert r.status_code == 200
    assert r.json() == {"enabled": False, "idle_s": autosleep.DEFAULT_IDLE_S}


def test_post_enable_persists_and_reflects(client):
    r = client.post("/autosleep", json={"enabled": True, "idle_s": 90})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/autosleep").json() == {"enabled": True, "idle_s": 90.0}


def test_post_disable(client):
    client.post("/autosleep", json={"enabled": True, "idle_s": 30})
    client.post("/autosleep", json={"enabled": False, "idle_s": 30})
    assert client.get("/autosleep").json()["enabled"] is False


def test_post_rejects_nonpositive_idle(client):
    r = client.post("/autosleep", json={"enabled": True, "idle_s": 0})
    assert r.status_code == 400
    assert r.json()["ok"] is False

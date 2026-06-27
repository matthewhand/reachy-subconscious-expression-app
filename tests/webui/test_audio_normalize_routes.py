"""Contract tests for the /audio/normalize config routes.

GET reports the current config (default OFF); POST persists it (FAMILY tier)
and rejects a target outside (0, 1]. The persistent file is redirected to
``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.tts import normalize
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(normalize, "NORMALIZE_FILE", tmp_path / "tts-normalize.json")


def test_get_default_off(client):
    r = client.get("/audio/normalize")
    assert r.status_code == 200
    assert r.json() == {"enabled": False, "target": normalize.DEFAULT_TARGET}


def test_post_enable_persists_and_reflects(client):
    r = client.post("/audio/normalize", json={"enabled": True, "target": 0.9})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/audio/normalize").json() == {"enabled": True, "target": 0.9}


def test_post_disable(client):
    client.post("/audio/normalize", json={"enabled": True, "target": 0.95})
    client.post("/audio/normalize", json={"enabled": False, "target": 0.95})
    assert client.get("/audio/normalize").json()["enabled"] is False


def test_post_rejects_out_of_range_target(client):
    r = client.post("/audio/normalize", json={"enabled": True, "target": 1.5})
    assert r.status_code == 400
    assert r.json()["ok"] is False

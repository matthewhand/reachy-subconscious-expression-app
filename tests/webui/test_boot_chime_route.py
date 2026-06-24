"""Contract tests for the /boot_chime route — default ON, FAMILY-tier POST."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import boot_chime
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(boot_chime, "BOOT_CHIME_FILE", tmp_path / "boot-chime")


def test_get_default_on(client):
    assert client.get("/boot_chime").json() == {"enabled": True}


def test_post_disable_then_get(client):
    r = client.post("/boot_chime", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/boot_chime").json() == {"enabled": False}


def test_post_reenable(client):
    client.post("/boot_chime", json={"enabled": False})
    client.post("/boot_chime", json={"enabled": True})
    assert client.get("/boot_chime").json() == {"enabled": True}

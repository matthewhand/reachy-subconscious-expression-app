"""Contract tests for the unified /config settings API (registry-driven).

GET lists every setting (spec + value); GET/{key} + PUT/{key} read/write one,
with a uniform ``{ok, key, value}`` envelope and 404/400 on unknown/invalid.
The antenna + autosleep persistent files are redirected to ``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app import antenna, autosleep
from reachy_subconscious_expression_app.guard import boot as guard_boot
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(autosleep, "AUTOSLEEP_FILE", tmp_path / "autosleep.json")
    monkeypatch.setattr(guard_boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")


def test_get_config_lists_settings(client):
    r = client.get("/config")
    assert r.status_code == 200
    settings = r.json()["settings"]
    keys = [s["key"] for s in settings]
    assert "antenna" in keys and "autosleep" in keys
    ant = next(s for s in settings if s["key"] == "antenna")
    assert ant["value"] == {"enabled": False}
    assert ant["auto_save"] is True
    assert ant["fields"][0]["type"] == "bool"


def test_get_config_key(client):
    b = client.get("/config/autosleep").json()
    assert b["ok"] is True and b["key"] == "autosleep"
    assert b["value"]["enabled"] is False


def test_get_config_unknown_404(client):
    r = client.get("/config/nope")
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_put_config_antenna(client):
    r = client.put("/config/antenna", json={"enabled": True})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "key": "antenna", "value": {"enabled": True}}
    assert client.get("/config/antenna").json()["value"] == {"enabled": True}


def test_put_config_autosleep(client):
    r = client.put("/config/autosleep", json={"enabled": True, "idle_s": 120})
    assert r.status_code == 200
    assert r.json()["value"] == {"enabled": True, "idle_s": 120.0}


def test_put_config_invalid_400(client):
    r = client.put("/config/autosleep", json={"enabled": True, "idle_s": 0})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_put_config_unknown_404(client):
    assert client.put("/config/nope", json={"x": 1}).status_code == 404

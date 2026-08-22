"""Contract tests for the unified /config settings API (registry-driven).

GET lists every setting (spec + value); GET/{key} + PUT/{key} read/write one,
with a uniform ``{ok, key, value}`` envelope and 404/400 on unknown/invalid.
The antenna + autosleep persistent files are redirected to ``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import antenna, autosleep
from reachy_subconscious_expression_app.guard import boot as guard_boot
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(antenna, "HARD_DISABLE", False)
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


# ---- DELETE /config/{key} — reset-to-default ------------------------------


@pytest.fixture
def _notify_isolation(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app import notifications as notif_mod
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", tmp_path / "batch-llm")
    monkeypatch.setattr(notif_mod, "INTRO_POOL_MODE_FILE", tmp_path / "intro-pool")


def test_delete_config_resets_to_default(client, _notify_isolation):
    client.put("/config/notify_batch_summary_llm", json={"enabled": False})
    assert client.get("/config/notify_batch_summary_llm").json()["value"] == {"enabled": False}
    r = client.delete("/config/notify_batch_summary_llm")
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True and b["cleared"] is True
    assert b["value"] == {"enabled": True}              # default on
    # idempotent: a second reset clears nothing but still succeeds
    assert client.delete("/config/notify_batch_summary_llm").json()["cleared"] is False


def test_delete_config_choice_setting(client, _notify_isolation):
    r = client.put("/config/notify_intro_pool", json={"mode": "fixed"})
    assert r.status_code == 200
    r = client.put("/config/notify_intro_pool", json={"mode": "bogus"})
    assert r.status_code == 400
    r = client.delete("/config/notify_intro_pool")
    assert r.json()["value"] == {"mode": "by_source"}


def test_delete_config_not_resettable_400(client):
    r = client.delete("/config/antenna")
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_delete_config_unknown_404(client):
    r = client.delete("/config/nope")
    assert r.status_code == 404

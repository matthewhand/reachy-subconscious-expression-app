"""Contract tests for the /boot_mode (on-boot mode) route.

GET reports the current mode (default ``statue``, issue #48 / 2583806) + the
option list; POST sets it (FAMILY tier), rejecting anything outside
disabled/sleep/statue/awake/guard. The persistent file is redirected to
``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.guard import boot
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")


def test_get_default_statue(client):
    r = client.get("/boot_mode")
    assert r.status_code == 200
    body = r.json()
    # 2583806 / issue #48: fresh boot stands still and waits (no auto-chat).
    assert body["mode"] == "statue"
    assert body["options"] == ["disabled", "sleep", "statue", "awake", "guard"]


@pytest.mark.parametrize("mode", ["disabled", "sleep", "statue", "awake", "guard"])
def test_post_each_mode_then_get(client, mode):
    r = client.post("/boot_mode", json={"mode": mode})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "mode": mode}
    assert client.get("/boot_mode").json()["mode"] == mode


def test_post_rejects_unknown_mode(client):
    r = client.post("/boot_mode", json={"mode": "banana"})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    # unchanged — file still missing, so the default ('statue') stands
    assert client.get("/boot_mode").json()["mode"] == "statue"


def test_guard_mode_is_legacy_compatible(client):
    """Setting guard via /boot_mode is what the old guard-on-boot ON wrote —
    boot.enabled() (the back-compat shim) must agree."""
    client.post("/boot_mode", json={"mode": "guard"})
    assert boot.enabled() is True
    client.post("/boot_mode", json={"mode": "sleep"})
    assert boot.enabled() is False

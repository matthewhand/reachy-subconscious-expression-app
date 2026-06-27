"""Contract tests for the /notify/expression toggle routes.

GET reports the current state (default ON); POST persists it (FAMILY tier).
The persistent flag is redirected to ``tmp_path``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.notifications import notify_expression
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_expression, "NOTIFY_EXPRESSION_FILE",
                        tmp_path / "notify-expression.json")


def test_get_default_on(client):
    r = client.get("/notify/expression")
    assert r.status_code == 200
    assert r.json() == {"enabled": True}


def test_post_disable_persists_and_reflects(client):
    r = client.post("/notify/expression", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/notify/expression").json() == {"enabled": False}


def test_post_reenable(client):
    client.post("/notify/expression", json={"enabled": False})
    client.post("/notify/expression", json={"enabled": True})
    assert client.get("/notify/expression").json()["enabled"] is True

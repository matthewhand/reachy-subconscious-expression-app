"""Issue #89 — POST /statue_rest writes the motors-off Statue verb.

Refused with a clear reason under sleep lock / e-stop. Existing
``POST /wake`` + ``pad_view=statue`` still writes ``wake:statue``.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def written(monkeypatch):
    out = []
    monkeypatch.setattr(live_contracts, "write_guardian_request",
                        lambda verb, arg=None: out.append((verb, arg)) or True)
    return out


def test_statue_rest_route_writes_verb(client, written):
    r = client.post("/statue_rest", json={"reason": "test"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["action"] == "statue_rest"
    assert body["verb"] == live_contracts.VERB_STATUE_REST
    assert written == [(live_contracts.VERB_STATUE_REST, None)]


def test_statue_rest_refused_when_sleep_locked(client, written, monkeypatch):
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "on")
    assert sleep_lock.lock(reason="test")
    r = client.post("/statue_rest")
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["reason"] == "sleep_locked"
    assert "sleep" in body["error"].lower()
    assert written == []


def test_statue_rest_refused_when_estopped(client, written):
    assert estop_latch.latch(reason="test")
    r = client.post("/statue_rest")
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["reason"] == "estopped"
    assert "e-stop" in body["error"].lower() or "estop" in body["error"].lower()
    assert written == []


def test_wake_statue_endpoint_unchanged(client, written, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import idle_mode
    monkeypatch.setattr(idle_mode, "set_config", lambda **_k: None)
    r = client.post(
        "/wake", data={"reason": "statue", "conversation": "false",
                       "pad_view": "statue"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert written == [(live_contracts.VERB_WAKE, "statue")]

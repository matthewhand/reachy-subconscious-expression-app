"""Timed sleep is queued through the existing family control boundary."""
import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import timed_sleep
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server


@pytest.mark.parametrize("body", [
    {}, {"duration_s": ""}, {"duration_s": 0}, {"duration_s": 86401},
    {"duration_s": 1.0}, {"duration_s": True}, {"duration_s": 60, "extra": 1},
])
def test_invalid_timed_sleep_never_enqueues(body):
    response = TestClient(server.app).post("/sleep/timed", json=body)
    assert response.status_code == 422
    assert live_contracts.drain_guardian_requests() == []


def test_timed_sleep_requires_family_auth_and_reports_queued(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "family-test-231")
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "on")
    client = TestClient(server.app, client=("192.0.2.5", 1234))
    body = {"duration_s": 14400}
    assert client.post("/sleep/timed", json=body).status_code == 401
    assert live_contracts.drain_guardian_requests() == []
    response = client.post("/sleep/timed", json=body, headers={
        "Authorization": "Bearer family-test-231",
    })
    assert response.status_code == 202
    assert response.json() == {
        "ok": True, "action": "sleep_for", "status": "queued", "duration_s": 14400,
    }
    assert live_contracts.drain_guardian_requests() == [(live_contracts.VERB_SLEEP_FOR, "14400")]
    assert not timed_sleep.is_armed()


def test_disabled_timed_sleep_returns_conflict(monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "off")
    response = TestClient(server.app).post("/sleep/timed", json={"duration_s": 60})
    assert response.status_code == 409
    assert live_contracts.drain_guardian_requests() == []


def test_state_only_reports_countdown_for_confirmed_sleep(monkeypatch):
    client = TestClient(server.app)
    assert timed_sleep.arm(3600)
    live_contracts.write_guardian_state("IDLE", sleep_locked=True)
    assert client.get("/state").json()["guardian"]["timed_sleep_remaining_s"] is None
    live_contracts.write_guardian_state("SLEEPING", sleep_locked=True)
    assert client.get("/state").json()["guardian"]["timed_sleep_remaining_s"] == 3600
    monkeypatch.setattr(live_contracts, "guardian_state_liveness", lambda snap: "offline")
    assert client.get("/state").json()["guardian"]["timed_sleep_remaining_s"] is None

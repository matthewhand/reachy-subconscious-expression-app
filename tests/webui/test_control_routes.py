"""Contract tests for the control router (/sleep, /wake, /control/*,
/simulate/*) — the operator surface.

Every route here SIGNALS the live processes through the shared file
contracts (`live_contracts.write_guardian_request` / the conv-inject
inbox); none of them may drive motors or the mic directly. These tests
pin the verb each route writes, the success/failure JSON shapes, and the
status codes — the parts a webui polish or router re-org can silently
break (exactly what happened to the e2e selectors on 2026-06-10).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.core import live_contracts, queue as queue_mod


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def verbs(monkeypatch):
    """Record every guardian-request verb written; default outcome ok."""
    written: list[tuple[str, str | None]] = []

    def fake_write(verb, arg=None):
        written.append((verb, arg))
        return True

    monkeypatch.setattr(live_contracts, "write_guardian_request", fake_write)
    return written


@pytest.fixture
def write_fails(monkeypatch):
    monkeypatch.setattr(live_contracts, "write_guardian_request",
                        lambda verb, arg=None: False)


@pytest.fixture
def desires_path(tmp_path, monkeypatch):
    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    return p


# ---- verb-writing routes: success shape + exact verb -----------------------


@pytest.mark.parametrize("path,verb,extra", [
    ("/sleep", live_contracts.VERB_SLEEP, {"action": "sleep"}),
    ("/wake", live_contracts.VERB_WAKE, {"action": "wake"}),
    ("/control/terminate_motors", live_contracts.VERB_KILL_MOTORS,
     {"verb": live_contracts.VERB_KILL_MOTORS}),
    ("/control/terminate_conversation", live_contracts.VERB_TERMINATE_CONV,
     {"verb": live_contracts.VERB_TERMINATE_CONV}),
    ("/guard/enter", live_contracts.VERB_ENTER_GUARD,
     {"verb": live_contracts.VERB_ENTER_GUARD}),
    ("/guard/exit", live_contracts.VERB_EXIT_GUARD,
     {"verb": live_contracts.VERB_EXIT_GUARD}),
])
def test_route_writes_exact_verb(client, verbs, path, verb, extra):
    r = client.post(path)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    for k, v in extra.items():
        assert body[k] == v
    assert [w[0] for w in verbs] == [verb]


@pytest.mark.parametrize("path", [
    "/sleep", "/wake",
    "/control/terminate_motors", "/control/terminate_conversation",
    "/guard/enter", "/guard/exit",
])
def test_route_500s_when_contract_write_fails(client, write_fails, path):
    r = client.post(path)
    assert r.status_code == 500
    body = r.json()
    assert body["ok"] is False
    assert body["error"]


def test_sleep_echoes_reason(client, verbs):
    r = client.post("/sleep", data={"reason": "bedtime-test"})
    assert r.json()["reason"] == "bedtime-test"


# ---- /control/reset_head: enqueue-only sidecar ------------------------------


def test_reset_head_queues_neutral_pose_marker(client, desires_path):
    r = client.post("/control/reset_head")
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "action": "reset_head"}
    import json as _json
    from reachy_subconscious_expression_app.core.schema import MotionDesire
    lines = desires_path.read_text().splitlines()
    assert len(lines) == 1
    d = MotionDesire.model_validate(_json.loads(lines[0]))
    assert d.primitives == ["neutral_pose"]
    assert d.interruptible is True


def test_reset_head_500s_on_enqueue_failure(client, monkeypatch):
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(queue_mod, "DesiresQueue", boom)
    r = client.post("/control/reset_head")
    assert r.status_code == 500
    assert r.json()["ok"] is False


# ---- /simulate/wake ----------------------------------------------------------


def test_simulate_wake_passes_model_arg(client, verbs):
    r = client.post("/simulate/wake", data={"model": "okay_nabu"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "verb": live_contracts.VERB_SIMULATE_WAKE,
                        "model": "okay_nabu"}
    assert verbs == [(live_contracts.VERB_SIMULATE_WAKE, "okay_nabu")]


def test_simulate_wake_empty_model_becomes_none(client, verbs):
    r = client.post("/simulate/wake", data={"model": "   "})
    assert r.status_code == 200
    assert r.json()["model"] is None
    assert verbs == [(live_contracts.VERB_SIMULATE_WAKE, None)]


def test_simulate_wake_500s_when_write_fails(client, write_fails):
    r = client.post("/simulate/wake")
    assert r.status_code == 500


# ---- /simulate/text -----------------------------------------------------------


@pytest.fixture
def inject_spy(monkeypatch):
    calls: list[tuple[str, str]] = []
    from reachy_subconscious_expression_app.agents import completion_handler

    def fake_inject(text, role="user"):
        calls.append((text, role))

    monkeypatch.setattr(completion_handler, "_inject_into_live_conv", fake_inject)
    return calls


def test_simulate_text_injects_user_role_by_default(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "hello robot"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "role": "user", "chars": 11}
    assert inject_spy == [("hello robot", "user")]


def test_simulate_text_system_role(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "ctx note", "role": "SYSTEM"})
    assert r.status_code == 200
    assert r.json()["role"] == "system"
    assert inject_spy == [("ctx note", "system")]


def test_simulate_text_unknown_role_falls_back_to_user(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "hi", "role": "narrator"})
    assert r.json()["role"] == "user"


def test_simulate_text_rejects_empty(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "   "})
    assert r.status_code == 400
    assert inject_spy == []


def test_simulate_text_500s_on_inject_failure(client, monkeypatch):
    from reachy_subconscious_expression_app.agents import completion_handler

    def boom(text, role="user"):
        raise OSError("inbox unwritable")

    monkeypatch.setattr(completion_handler, "_inject_into_live_conv", boom)
    r = client.post("/simulate/text", data={"text": "hi"})
    assert r.status_code == 500

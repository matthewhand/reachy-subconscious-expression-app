"""Issue #48 — the WebUI Statue pad asks the guardian to WAIT in Statue
(``wake:statue``), not just a plain no-chat body wake."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import idle_mode
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def written(monkeypatch):
    out = []
    monkeypatch.setattr(live_contracts, "write_guardian_request",
                        lambda verb, arg=None: out.append((verb, arg)) or True)
    monkeypatch.setattr(idle_mode, "set_config", lambda **_k: None)
    return out


def test_statue_pad_writes_wake_statue(written):
    r = TestClient(server.app).post(
        "/wake", data={"reason": "statue", "conversation": "false",
                       "pad_view": "statue"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert written == [(live_contracts.VERB_WAKE, "statue")]


def test_other_no_chat_pads_still_write_no_conv(written):
    TestClient(server.app).post(
        "/wake", data={"reason": "animated", "conversation": "false",
                       "pad_view": "animated"})
    assert written == [(live_contracts.VERB_WAKE, "no_conv")]


def test_chat_wake_unchanged(written):
    TestClient(server.app).post(
        "/wake", data={"reason": "chat", "conversation": "true",
                       "pad_view": "chat"})
    assert written == [(live_contracts.VERB_WAKE, None)]

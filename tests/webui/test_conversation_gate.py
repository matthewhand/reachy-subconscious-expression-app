"""Host-only navbar chat gate: GET/POST /control/conversation.

Off hangs up via terminate_conv and does not POST /wake. /wake with
conversation=true is forced to no_conv while the gate is off.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import chat_gate, server


@pytest.fixture
def client():
    return TestClient(server.app)


def test_get_default_on(client):
    r = client.get("/control/conversation")
    assert r.status_code == 200
    assert r.json() == {"enabled": True}


def test_post_disable_hangs_up_without_wake(client, monkeypatch):
    written = []

    def fake_write(verb, arg=None):
        written.append((verb, arg))
        return True

    monkeypatch.setattr(live_contracts, "write_guardian_request", fake_write)
    r = client.post("/control/conversation", json={"enabled": False})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["enabled"] is False
    assert body["hung_up"] is True
    assert written == [(live_contracts.VERB_TERMINATE_CONV, None)]
    assert client.get("/control/conversation").json() == {"enabled": False}


def test_post_enable_does_not_wake(client, monkeypatch):
    written = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True,
    )
    client.post("/control/conversation", json={"enabled": False})
    written.clear()
    r = client.post("/control/conversation", json={"enabled": True})
    assert r.status_code == 200
    assert r.json()["enabled"] is True
    assert written == []
    assert client.get("/control/conversation").json() == {"enabled": True}


def test_wake_respects_gate_off(client, monkeypatch):
    written = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True,
    )
    chat_gate.set_enabled(False)
    r = client.post("/wake", data={"reason": "active", "conversation": "true"})
    assert r.status_code == 200
    assert r.json()["conversation"] is False
    assert written == [(live_contracts.VERB_WAKE, "no_conv")]


def test_navbar_chat_button_wired():
    base = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/templates/base.html"
        ).read_text(encoding="utf-8")
    )
    assert 'data-testid="topbar-chat"' in base
    assert "/control/conversation" in base
    assert "toggleChat()" in base
    glance = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/templates/glance.html"
        ).read_text(encoding="utf-8")
    )
    assert 'data-testid="toggle-chat"' in glance
    assert "selectView('chat')" not in glance
    assert "@click=\"togglePadChat()\"" in glance
    assert "hud().toggleChat()" not in glance
    js = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/static/glance_mode.js"
        ).read_text(encoding="utf-8")
    )
    assert "loadPadToggles" in js
    assert "padView === 'animated' || this.padView === 'statue') chat = false" not in js
    assert "let chat = this._chatAllowed();" in js



def test_wake_toggle_locked_while_chat_live():
    base = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/templates/base.html"
        ).read_text(encoding="utf-8")
    )
    glance = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/templates/glance.html"
        ).read_text(encoding="utf-8")
    )
    js = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/static/glance_mode.js"
        ).read_text(encoding="utf-8")
    )
    assert "wakeLockedByChat()" in base
    assert "wakeListeningShown()" in base
    assert ":disabled=\"wakeBusy || wakeLockedByChat()\"" in base
    assert "wakeLockedByChat()" in glance
    assert ":disabled=\"wakeBusy || wakeLockedByChat()\"" in glance
    assert "if (this.wakeLockedByChat()) return;" in js
    assert "c.alive" not in js[js.find("chatLive()"): js.find("lifecycleConfirmed()")]
    assert "suspend_for_conversation" not in base  # HUD never POSTs /wake

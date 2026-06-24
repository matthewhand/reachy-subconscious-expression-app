"""Inbound Slack monitor — /integrations/slack/channels + /monitor routes and
the Integrations-tab panel render. Slack network fully mocked."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.integrations import slack, slack_monitor
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(slack_monitor, "MONITORS_FILE", tmp_path / "mons.json")
    monkeypatch.setattr(slack_monitor, "CURSORS_FILE", tmp_path / "cursors.json")
    monkeypatch.setattr(slack, "_secret", lambda key: "")  # default: no token


def test_channels_no_token(client):
    b = client.get("/integrations/slack/channels").json()
    assert b["ok"] is False and b["error"] == "no_token"
    assert b["channels"] == []
    assert "channels:read" in b["hint"]


def test_channels_lists_with_monitor_flags(client, monkeypatch):
    monkeypatch.setattr(slack, "_secret", lambda key: "xoxb-token")
    monkeypatch.setattr(slack.SlackClient, "list_channels",
                        lambda self, **k: {"ok": True, "channels": [
                            {"id": "C1", "name": "open-hivemind",
                             "is_member": True, "is_private": False},
                            {"id": "C2", "name": "random",
                             "is_member": True, "is_private": False},
                        ]})
    slack_monitor.set_monitor("C1", monitor=True, name="open-hivemind",
                              policy="mentions")
    b = client.get("/integrations/slack/channels").json()
    assert b["ok"] is True
    by_id = {c["id"]: c for c in b["channels"]}
    assert by_id["C1"]["monitor"] is True and by_id["C1"]["policy"] == "mentions"
    assert by_id["C2"]["monitor"] is False


def test_channels_scope_error_surfaced(client, monkeypatch):
    monkeypatch.setattr(slack, "_secret", lambda key: "xoxb-token")
    monkeypatch.setattr(slack.SlackClient, "list_channels",
                        lambda self, **k: {"ok": False, "error": "missing_scope"})
    b = client.get("/integrations/slack/channels").json()
    assert b["ok"] is False and b["error"] == "missing_scope"
    assert "channels:read" in b["hint"]


def test_set_monitor_endpoint_roundtrip(client):
    r = client.post("/integrations/slack/monitor",
                    json={"channel_id": "C9", "name": "hive",
                          "monitor": True, "policy": "all"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "C9" in r.json()["monitors"]
    r2 = client.post("/integrations/slack/monitor",
                     json={"channel_id": "C9", "monitor": False})
    assert "C9" not in r2.json()["monitors"]


def test_set_monitor_requires_channel(client):
    r = client.post("/integrations/slack/monitor", json={"monitor": True})
    assert r.status_code == 400


def test_integrations_tab_renders_monitor_panel(client):
    html = client.get("/integrations").text
    assert 'data-testid="slack-monitor-panel"' in html
    assert 'data-testid="slack-channels-table"' in html
    assert "/integrations/slack/channels" in html
    assert "/integrations/slack/monitor" in html

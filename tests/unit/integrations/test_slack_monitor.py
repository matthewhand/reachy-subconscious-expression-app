"""Inbound Slack monitoring — read methods, per-channel monitor config, and the
poll that enqueues notifications for new messages. Fully offline: the network
is mocked at the SlackClient._urlopen seam and poll_once takes injected
client/queue fakes."""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.integrations import slack, slack_monitor


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(slack_monitor, "MONITORS_FILE", tmp_path / "mons.json")
    monkeypatch.setattr(slack_monitor, "CURSORS_FILE", tmp_path / "cursors.json")


# ---- SlackClient read methods (mock the _urlopen seam) -------------------

def _client_returning(payload):
    c = slack.SlackClient("xoxb-test")
    c._urlopen = lambda req: (200, json.dumps(payload).encode())
    return c


def test_list_channels_parses():
    c = _client_returning({"ok": True, "channels": [
        {"id": "C1", "name": "open-hivemind", "is_member": True, "is_private": False},
        {"id": "C2", "name": "random", "is_member": False, "is_private": False},
    ]})
    res = c.list_channels()
    assert res["ok"] is True
    assert {ch["name"] for ch in res["channels"]} == {"open-hivemind", "random"}


def test_list_channels_propagates_error():
    c = _client_returning({"ok": False, "error": "missing_scope"})
    assert c.list_channels() == {"ok": False, "error": "missing_scope"}


def test_channel_history_filters_and_orders():
    c = _client_returning({"ok": True, "messages": [
        {"ts": "3.0", "user": "U1", "text": "third"},
        {"ts": "2.0", "subtype": "channel_join", "text": "joined"},
        {"ts": "1.0", "bot_id": "B1", "text": "bot post"},
        {"ts": "0.5", "user": "U2", "text": "first"},
    ]})
    res = c.channel_history("C1")
    assert res["ok"] is True
    # subtype + bot filtered; returned oldest→newest
    assert [m["text"] for m in res["messages"]] == ["first", "third"]


# ---- monitor config ------------------------------------------------------

def test_set_monitor_roundtrip_and_policy():
    slack_monitor.set_monitor("C1", monitor=True, name="open-hivemind",
                              policy="mentions")
    assert slack_monitor.monitors() == {
        "C1": {"name": "open-hivemind", "policy": "mentions"}}
    slack_monitor.set_monitor("C2", monitor=True, name="x", policy="bogus")
    assert slack_monitor.monitors()["C2"]["policy"] == "all"  # invalid → default


def test_unmonitor_removes_and_drops_cursor():
    slack_monitor.set_monitor("C1", monitor=True, name="x")
    slack_monitor._write_cursors({"C1": "9.9"})
    slack_monitor.set_monitor("C1", monitor=False)
    assert "C1" not in slack_monitor.monitors()
    assert "C1" not in slack_monitor._read_cursors()


# ---- poll_once -----------------------------------------------------------

class _FakeClient:
    def __init__(self, by_channel):
        self._by = by_channel
        self.calls = []

    def channel_history(self, channel, *, oldest="", limit=50):
        self.calls.append((channel, oldest))
        return self._by.get(channel, {"ok": True, "messages": []})


class _FakeQueue:
    def __init__(self):
        self.items = []

    def enqueue(self, req, *, source=None):
        self.items.append((req, source))
        return req


def test_poll_first_sync_seeds_cursor_no_flood():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "1.0", "user": "U", "text": "old1"},
        {"ts": "2.0", "user": "U", "text": "old2"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 0  # no backlog flood
    assert q.items == []
    assert slack_monitor._read_cursors()["C1"] == "2.0"  # cursor seeded


def test_poll_enqueues_new_messages_after_cursor():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "user": "U", "text": "hello team"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 1
    req, source = q.items[0]
    assert req.message == "hello team"
    assert req.title == "Slack #hive"
    assert source == "slack:C1"
    assert slack_monitor._read_cursors()["C1"] == "3.0"
    assert cl.calls == [("C1", "2.0")]  # polled since the cursor


def test_poll_mentions_policy_filters():
    slack_monitor.set_monitor("C1", monitor=True, name="hive", policy="mentions")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "user": "U", "text": "just chatter"},
        {"ts": "4.0", "user": "U", "text": "hey <@U999> look"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 1
    assert q.items[0][0].message == "hey <@U999> look"


def test_poll_no_monitors_is_noop():
    assert slack_monitor.poll_once(client=_FakeClient({}), queue=_FakeQueue()) == 0


def test_poll_channel_error_is_skipped():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": False, "error": "missing_scope"}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 0  # skipped, no crash


# ---- bot status ("relaying to the robot") --------------------------------

class _StatusClient:
    def __init__(self):
        self.calls = []

    def set_status(self, text, *, emoji="", expiration=0):
        self.calls.append((text, emoji))
        return {"ok": True}


def test_sync_bot_status_set_while_monitoring():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    cl = _StatusClient()
    assert slack_monitor.sync_bot_status(client=cl) == {"ok": True}
    assert cl.calls == [("Notifying via Reachy", ":robot_face:")]


def test_sync_bot_status_cleared_when_none_monitored():
    cl = _StatusClient()  # no monitors configured
    slack_monitor.sync_bot_status(client=cl)
    assert cl.calls == [("", "")]  # cleared


def test_set_status_calls_users_profile_set():
    c = slack.SlackClient("xoxb")
    sent = {}

    def fake_urlopen(req):
        sent["url"] = req.full_url
        sent["data"] = req.data or b""
        return (200, b'{"ok": true}')

    c._urlopen = fake_urlopen
    assert c.set_status("Notifying via Reachy", emoji=":robot_face:") == {"ok": True}
    assert sent["url"].endswith("/users.profile.set")
    assert b"status_text" in sent["data"] and b"robot_face" in sent["data"]

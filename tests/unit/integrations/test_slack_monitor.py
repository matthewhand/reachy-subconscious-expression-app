"""Inbound Slack monitoring — read methods, per-channel monitor config, and the
poll that enqueues notifications for new messages. Fully offline: the network
is mocked at the SlackClient._urlopen seam and poll_once takes injected
client/queue fakes."""

from __future__ import annotations

import json
import logging

import pytest

from reachy_subconscious_expression_app.integrations import slack, slack_monitor
from reachy_subconscious_expression_app.notifications import (
    NotificationQueue,
    drain_notifications_to_desires,
    set_quiet_window,
)
from reachy_subconscious_expression_app.notifications.quiet import _is_critical
from reachy_subconscious_expression_app.core.queue import DesiresQueue


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(slack_monitor, "MONITORS_FILE", tmp_path / "mons.json")
    monkeypatch.setattr(slack_monitor, "CURSORS_FILE", tmp_path / "cursors.json")
    # Existing tests use tiny synthetic Slack ts ("2.0"). Those are decades
    # stale vs wall-clock, so disable the age guard unless a test opts in.
    monkeypatch.setenv("REACHY_SLACK_CURSOR_MAX_AGE_S", "0")
    slack_monitor.reset_history_backoff()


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


def test_channel_history_keeps_bots_drops_subtypes_and_tracks_latest_ts():
    c = _client_returning({"ok": True, "messages": [
        {"ts": "3.0", "user": "U1", "text": "third"},
        {"ts": "2.0", "subtype": "channel_join", "text": "joined"},
        {"ts": "1.0", "bot_id": "B1", "username": "hermes", "text": "bot post"},
        {"ts": "0.5", "user": "U2", "text": "first"},
    ]})
    res = c.channel_history("C1")
    assert res["ok"] is True
    # bots/agents pass through; system subtypes stay off the announce list
    assert [m["text"] for m in res["messages"]] == ["first", "bot post", "third"]
    assert res["messages"][1]["username"] == "hermes"
    # latest_ts includes the filtered join so the read cursor can still advance
    assert res["latest_ts"] == "3.0"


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

    def users_info(self, uid):
        return {"ok": False}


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
    assert req.title == "Slack #hive — U"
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


# ---- issue #99: NOTIFICATION: prefix, bots, cursor, backoff --------------


def test_notification_prefix_detection_and_strip():
    assert slack_monitor.is_notification_prefixed("NOTIFICATION: dinner")
    assert slack_monitor.is_notification_prefixed("  notification:  dinner")
    assert slack_monitor.is_notification_prefixed("Notification:dinner")
    assert not slack_monitor.is_notification_prefixed("not a notification")
    assert not slack_monitor.is_notification_prefixed("NOTIFY: x")
    assert slack_monitor.strip_notification_prefix("  NOTIFICATION: dinner is ready") == (
        "dinner is ready")
    assert slack_monitor.strip_notification_prefix("hello") == "hello"


def test_poll_prefixed_message_always_enqueued_stripped():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "user": "U42", "text": "  NOTIFICATION: dinner is ready"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 1
    req, source = q.items[0]
    assert req.message == "dinner is ready"
    assert "NOTIFICATION" not in req.message
    assert req.urgency == "high"
    assert (req.data or {}).get("classified", {}).get("urgency") == "high"
    assert (req.data or {}).get("classified", {}).get("spoken_announcement") == (
        "dinner is ready")
    assert source == "slack:C1"


def test_poll_prefixed_bot_message_uses_bot_name():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "bot_id": "B9", "username": "hermes",
         "text": "NOTIFICATION: build passed"},
        {"ts": "4.0", "bot_id": "B8",
         "bot_profile": {"name": "Night Agent"},
         "text": "notification: battery low"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 2
    first, second = q.items[0][0], q.items[1][0]
    assert first.message == "build passed"
    assert first.title == "Slack #hive — hermes"
    assert first.intro_text == "hermes says, via Slack."
    assert second.message == "battery low"
    assert second.title == "Slack #hive — Night Agent"
    assert second.intro_text == "Night Agent says, via Slack."


def test_poll_unprefixed_ignore_drops_plain_keeps_prefixed():
    slack.set_config(slack_unprefixed="ignore")
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "user": "U1", "text": "just chatter"},
        {"ts": "4.0", "user": "U1", "text": "NOTIFICATION: only this"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 1
    assert q.items[0][0].message == "only this"
    assert slack_monitor._read_cursors()["C1"] == "4.0"


def test_poll_unprefixed_classify_keeps_plain_without_bypass():
    assert slack.config()["slack_unprefixed"] == "classify"
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "user": "U1", "text": "just chatter"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 1
    req = q.items[0][0]
    assert req.message == "just chatter"
    assert req.urgency is None
    assert not (req.data or {}).get("classified")


def test_cursor_advances_when_history_is_bot_only():
    """Root cause of the stuck #nemohermes cursor: conversations.history
    succeeds, but bot/agent rows were stripped before poll_once saw their
    timestamps, so newest stayed equal to the July cursor and was never
    written. Bot-only history must still advance the cursor."""
    slack_monitor.set_monitor("C99", monitor=True, name="nemohermes")
    slack_monitor._write_cursors({"C99": "100.0"})
    c = slack.SlackClient("xoxb-test")

    def fake_urlopen(req):
        if req.full_url.endswith("/conversations.history"):
            return (200, json.dumps({
                "ok": True,
                "messages": [
                    {"ts": "201.0", "bot_id": "B99", "username": "hermes",
                     "text": "NOTIFICATION: ping"},
                    {"ts": "200.0", "bot_id": "B99", "username": "hermes",
                     "text": "heartbeat"},
                ],
            }).encode())
        return (200, b'{"ok": false}')

    c._urlopen = fake_urlopen
    q = _FakeQueue()
    slack_monitor.poll_once(client=c, queue=q)
    assert slack_monitor._read_cursors()["C99"] == "201.0"
    assert [item[0].message for item in q.items] == ["heartbeat", "ping"]


def test_cursor_advances_past_subtype_only_page():
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "10.0"})
    c = slack.SlackClient("xoxb-test")

    def fake_urlopen(req):
        return (200, json.dumps({
            "ok": True,
            "messages": [
                {"ts": "12.0", "subtype": "channel_join", "text": "joined"},
                {"ts": "11.0", "subtype": "channel_leave", "text": "left"},
            ],
        }).encode())

    c._urlopen = fake_urlopen
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=c, queue=q) == 0
    assert slack_monitor._read_cursors()["C1"] == "12.0"


def test_channel_not_found_logged_once_then_backed_off(caplog):
    slack_monitor.set_monitor("Cgone", monitor=True, name="gone")
    slack_monitor._write_cursors({"Cgone": "1.0"})
    cl = _FakeClient({"Cgone": {"ok": False, "error": "channel_not_found"}})
    q = _FakeQueue()
    with caplog.at_level(logging.WARNING, logger="slack_monitor"):
        assert slack_monitor.poll_once(client=cl, queue=q) == 0
        assert slack_monitor.poll_once(client=cl, queue=q) == 0
    warns = [r.message for r in caplog.records if "channel_not_found" in r.message]
    assert len(warns) == 1
    assert cl.calls == [("Cgone", "1.0")]  # second poll did not hit Slack


# ---- issue #99 follow-up: stale cursor + per-poll cap --------------------

# 2025-07-01 00:00:00 UTC — the live #nemohermes cursor vintage.
_JULY_TS = 1751328000.0


def test_cursor_max_age_and_enqueue_cap_defaults(monkeypatch):
    monkeypatch.delenv("REACHY_SLACK_CURSOR_MAX_AGE_S", raising=False)
    monkeypatch.delenv("REACHY_SLACK_MAX_ENQUEUE_PER_POLL", raising=False)
    assert slack_monitor.DEFAULT_CURSOR_MAX_AGE_S == 6 * 3600
    assert slack_monitor.cursor_max_age_s() == 6 * 3600
    assert slack_monitor.DEFAULT_MAX_ENQUEUE_PER_POLL == 5
    assert slack_monitor.max_enqueue_per_poll() == 5


def test_stale_cursor_reseeds_without_enqueueing(monkeypatch, caplog):
    """A July cursor must not replay three months of bot traffic on deploy."""
    monkeypatch.setattr(slack_monitor, "cursor_max_age_s",
                        lambda: slack_monitor.DEFAULT_CURSOR_MAX_AGE_S)
    now = _JULY_TS + 90 * 24 * 3600
    newest = f"{now - 10:.0f}.0"
    slack_monitor.set_monitor("C99", monitor=True, name="nemohermes")
    slack_monitor._write_cursors({"C99": f"{_JULY_TS:.0f}.0"})
    cl = _FakeClient({"C99": {"ok": True, "messages": [
        {"ts": f"{now - 30:.0f}.0", "bot_id": "B1", "username": "hermes",
         "text": "NOTIFICATION: old one"},
        {"ts": newest, "bot_id": "B1", "username": "hermes",
         "text": "NOTIFICATION: latest"},
    ], "latest_ts": newest}})
    q = _FakeQueue()
    with caplog.at_level(logging.INFO, logger="slack_monitor"):
        assert slack_monitor.poll_once(client=cl, queue=q, now=now) == 0
    assert q.items == []
    assert slack_monitor._read_cursors()["C99"] == newest
    stale_logs = [r.message for r in caplog.records if "stale cursor" in r.message]
    assert len(stale_logs) == 1


def test_stale_cursor_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(slack_monitor, "cursor_max_age_s",
                        lambda: slack_monitor.DEFAULT_CURSOR_MAX_AGE_S)
    now = _JULY_TS + 90 * 24 * 3600
    newest = f"{now - 10:.0f}.0"
    slack_monitor.set_monitor("C99", monitor=True, name="nemohermes")
    payload = {"ok": True, "messages": [
        {"ts": newest, "user": "U1", "text": "hello"},
    ], "latest_ts": newest}
    cl = _FakeClient({"C99": payload})
    q = _FakeQueue()
    with caplog.at_level(logging.INFO, logger="slack_monitor"):
        slack_monitor._write_cursors({"C99": f"{_JULY_TS:.0f}.0"})
        slack_monitor.poll_once(client=cl, queue=q, now=now)
        slack_monitor._write_cursors({"C99": f"{_JULY_TS:.0f}.0"})
        slack_monitor.poll_once(client=cl, queue=q, now=now)
    stale_logs = [r.message for r in caplog.records if "stale cursor" in r.message]
    assert len(stale_logs) == 1
    assert q.items == []


def test_fresh_cursor_still_enqueues(monkeypatch):
    monkeypatch.setattr(slack_monitor, "cursor_max_age_s",
                        lambda: slack_monitor.DEFAULT_CURSOR_MAX_AGE_S)
    now = 1_700_000_000.0
    cursor = f"{now - 600:.0f}.0"  # 10 minutes old — inside the 6h window
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": cursor})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": f"{now - 30:.0f}.0", "user": "U1", "text": "just in"},
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q, now=now) == 1
    assert q.items[0][0].message == "just in"


def test_enqueue_cap_summarises_overflow(monkeypatch):
    monkeypatch.setattr(slack_monitor, "max_enqueue_per_poll", lambda: 5)
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": str(3.0 + i), "user": "U1", "text": f"msg-{i}"} for i in range(8)
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 6  # 5 + summary
    texts = [item[0].message for item in q.items]
    assert texts[:5] == [f"msg-{i}" for i in range(5)]
    assert texts[5] == "3 more Slack messages"
    assert q.items[5][0].title == "Slack #hive"


def test_enqueue_cap_exact_limit_has_no_summary(monkeypatch):
    monkeypatch.setattr(slack_monitor, "max_enqueue_per_poll", lambda: 5)
    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": str(3.0 + i), "user": "U1", "text": f"msg-{i}"} for i in range(5)
    ]}})
    q = _FakeQueue()
    assert slack_monitor.poll_once(client=cl, queue=q) == 5
    assert [item[0].message for item in q.items] == [f"msg-{i}" for i in range(5)]


def test_prefixed_bypasses_classifier_but_respects_quiet(
    tmp_path, monkeypatch,
):
    """NOTIFICATION: skips the LLM worth-announcing call (pre-classified)
    but stays non-critical so quiet hours / sleep still hold it."""
    import reachy_subconscious_expression_app.notifications as notif_mod

    slack_monitor.set_monitor("C1", monitor=True, name="hive")
    slack_monitor._write_cursors({"C1": "2.0"})
    cl = _FakeClient({"C1": {"ok": True, "messages": [
        {"ts": "3.0", "user": "U1", "text": "NOTIFICATION: bins out tonight"},
    ]}})
    q = _FakeQueue()
    slack_monitor.poll_once(client=cl, queue=q)
    req = q.items[0][0]
    assert (req.data or {}).get("classified")
    assert _is_critical(req) is False

    called = {"n": 0}

    def must_not_classify(*a, **kw):
        called["n"] += 1
        raise AssertionError("prefixed Slack must skip the LLM classifier")

    monkeypatch.setattr(notif_mod, "classify_notification", must_not_classify)
    nq = NotificationQueue(path=tmp_path / "notifications.jsonl")
    dq = DesiresQueue(path=tmp_path / "desires.jsonl")
    nq.enqueue(req, source="slack:C1")
    set_quiet_window(3600)
    out = drain_notifications_to_desires(
        notif_queue=nq, desires_queue=dq, coalesce_state={})
    assert called["n"] == 0
    assert out["drained"] == 0
    assert dq.depth() == 0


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

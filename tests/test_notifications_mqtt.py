"""M20.5 — MQTT-backed notification queue. Tested with a fake paho client
so we don't need a live broker. Live HA-broker integration is a user-side
config step (MQTT_HOST=homeassistant.local etc.)."""

from __future__ import annotations

import json
import threading
import time

import pytest

from reachy_subconscious_expression_app.notifications import NotificationRequest


class _FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode()


class _FakeMQTTClient:
    """Stub paho.mqtt.client.Client. Records publish calls, exposes a way
    for tests to simulate incoming messages."""

    def __init__(self, client_id=None):
        self.client_id = client_id
        self.connected = False
        self.published: list[tuple[str, bytes, int, bool]] = []
        self.subscriptions: list[str] = []
        self.on_connect = None
        self.on_message = None
        self._loop_running = False
        self._username = None
        self._password = None

    def username_pw_set(self, u, p):
        self._username, self._password = u, p

    def connect(self, host, port, keepalive=60):
        self.connected = True
        # paho fires on_connect from the loop; we fire synchronously here.
        if self.on_connect:
            self.on_connect(self, None, None, 0)

    def disconnect(self):
        self.connected = False

    def loop_start(self):
        self._loop_running = True

    def loop_stop(self):
        self._loop_running = False

    def publish(self, topic, payload=b"", qos=0, retain=False):
        if isinstance(payload, str):
            payload = payload.encode()
        self.published.append((topic, payload, qos, retain))

    def subscribe(self, topic, qos=0):
        self.subscriptions.append(topic)

    # Helpers tests use to simulate a retained message arriving:
    def deliver_message(self, topic, payload):
        if self.on_message:
            self.on_message(self, None, _FakeMessage(topic, payload))


@pytest.fixture
def factory():
    """Returns the fake-client factory + the per-instance fake we'll inspect."""
    holder = {}
    def make(client_id=None):
        c = _FakeMQTTClient(client_id=client_id)
        holder["client"] = c
        return c
    return make, holder


def test_construct_and_connect(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    q = MQTTNotificationQueue(client_factory=make)
    assert holder["client"].connected is True
    # Subscribed to the pending topic glob
    assert any("pending/+" in t for t in holder["client"].subscriptions)


def test_enqueue_publishes_retained(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    q = MQTTNotificationQueue(client_factory=make)
    item = q.enqueue(NotificationRequest(message="hi"))
    # Inspect what was published
    topic, payload, qos, retain = holder["client"].published[-1]
    assert topic.startswith("reachy/notify/pending/")
    assert topic.endswith(item.id)
    assert retain is True
    assert qos >= 1
    parsed = json.loads(payload.decode())
    assert parsed["id"] == item.id
    assert parsed["request"]["message"] == "hi"


def test_peek_undelivered_reflects_published(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, _ = factory
    q = MQTTNotificationQueue(client_factory=make)
    a = q.enqueue(NotificationRequest(message="first"))
    time.sleep(0.001)
    b = q.enqueue(NotificationRequest(message="second"))
    pending = q.peek_undelivered()
    assert [p.id for p in pending] == [a.id, b.id]


def test_mark_delivered_clears_retain_and_publishes_delivered(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    q = MQTTNotificationQueue(client_factory=make)
    a = q.enqueue(NotificationRequest(message="x"))

    assert q.mark_delivered(a.id) is True
    # Two new publishes: the empty retain clear + the delivered log
    publishes_after = holder["client"].published[-2:]
    clear, delivered_log = publishes_after
    assert clear[0].endswith(f"pending/{a.id}")
    assert clear[1] == b""
    assert clear[3] is True  # retain=True (clears the retain)
    assert delivered_log[0].endswith(f"delivered/{a.id}")
    assert delivered_log[3] is False  # delivered log is NOT retained

    assert q.peek_undelivered() == []


def test_mark_delivered_unknown_returns_false(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, _ = factory
    q = MQTTNotificationQueue(client_factory=make)
    assert q.mark_delivered("nope") is False


def test_retained_message_replay_rebuilds_state(factory):
    """When connecting to a broker that already has retained pending
    messages, on_message should restore them into the local map."""
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    q = MQTTNotificationQueue(client_factory=make)
    c = holder["client"]
    payload = json.dumps({
        "id": "abc-id",
        "received_at": time.time(),
        "request": {"message": "from before restart", "source": "mqtt"},
        "classified": None,
        "delivered": False,
        "delivered_at": None,
    })
    c.deliver_message("reachy/notify/pending/abc-id", payload)
    pending = q.peek_undelivered()
    assert len(pending) == 1
    assert pending[0].request["message"] == "from before restart"


def test_empty_retained_message_removes_from_pending(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    q = MQTTNotificationQueue(client_factory=make)
    c = holder["client"]
    # First make one pending
    c.deliver_message("reachy/notify/pending/foo", json.dumps({
        "id": "foo", "received_at": time.time(),
        "request": {"message": "x"}, "classified": None,
        "delivered": False, "delivered_at": None,
    }))
    assert len(q.peek_undelivered()) == 1
    # Now broker tells us it's cleared
    c.deliver_message("reachy/notify/pending/foo", b"")
    assert q.peek_undelivered() == []


def test_username_password_passed_through(factory, monkeypatch):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    monkeypatch.setenv("MQTT_USERNAME", "reachy")
    monkeypatch.setenv("MQTT_PASSWORD", "s3cret")
    q = MQTTNotificationQueue(client_factory=make)
    assert holder["client"]._username == "reachy"
    assert holder["client"]._password == "s3cret"


def test_custom_base_topic(factory, monkeypatch):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, holder = factory
    monkeypatch.setenv("MQTT_BASE_TOPIC", "house/robot/alerts")
    q = MQTTNotificationQueue(client_factory=make)
    item = q.enqueue(NotificationRequest(message="hi"))
    topic, *_ = holder["client"].published[-1]
    assert topic.startswith("house/robot/alerts/pending/")


def test_stats_reports_pending_count(factory):
    from reachy_subconscious_expression_app.notifications_mqtt import MQTTNotificationQueue
    make, _ = factory
    q = MQTTNotificationQueue(client_factory=make)
    q.enqueue(NotificationRequest(message="a"))
    q.enqueue(NotificationRequest(message="b"))
    assert q.stats()["pending"] == 2

"""M20.14 — generic MQTT event-bus SUBSCRIBER (inbound side).

All tested with fakes; NO live broker required. Covers:
  * each built-in adapter maps a sample (topic, payload) to the right
    NotificationRequest (urgency / message / source)
  * raw_json validates + rejects garbage
  * the per-source throttle suppresses a 2nd message inside the window
  * the subscriber dispatches via the adapter table + enqueues through the
    injected enqueue path
  * unknown topic / unknown adapter is dropped safely
  * no-topics-configured => spawn_default_subscriber() returns None (the
    default — default behaviour unchanged)
  * topic_matches `+` / `#` wildcard semantics
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.notifications import NotificationRequest
from reachy_subconscious_expression_app.notifications import mqtt_sub as sub_mod
from reachy_subconscious_expression_app.notifications.mqtt_sub import (
    MQTTSubscriber,
    adapter_ha_state,
    adapter_plain_text,
    adapter_raw_json,
    parse_topic_map,
    register_adapter,
    spawn_default_subscriber,
    topic_matches,
)


# ---- topic matching -----------------------------------------------------


@pytest.mark.parametrize("pattern,topic,expected", [
    ("homeassistant/+/+/state", "homeassistant/binary_sensor/door/state", True),
    ("homeassistant/+/+/state", "homeassistant/sensor/temp/state", True),
    ("homeassistant/+/+/state", "homeassistant/sensor/temp/attributes", False),
    ("homeassistant/+/+/state", "homeassistant/sensor/temp", False),  # too short
    ("reachy/#", "reachy/raw", True),
    ("reachy/#", "reachy/a/b/c", True),
    ("reachy/#", "other/raw", False),
    ("sensors/+/temp", "sensors/kitchen/temp", True),
    ("sensors/+/temp", "sensors/kitchen/living/temp", False),
    ("exact/topic", "exact/topic", True),
    ("exact/topic", "exact/topic/extra", False),
])
def test_topic_matches(pattern, topic, expected):
    assert topic_matches(pattern, topic) is expected


# ---- env / topic-map parsing -------------------------------------------


def test_parse_topic_map_basic():
    m = parse_topic_map("homeassistant/+/+/state=ha_state, reachy/raw=raw_json")
    assert m == {
        "homeassistant/+/+/state": "ha_state",
        "reachy/raw": "raw_json",
    }


def test_parse_topic_map_bare_defaults_plain_text():
    m = parse_topic_map("reachy/text")
    assert m == {"reachy/text": "plain_text"}


def test_parse_topic_map_empty_and_none():
    assert parse_topic_map("") == {}
    assert parse_topic_map(None) == {}
    assert parse_topic_map("  ,  ,") == {}


# ---- adapter: ha_state --------------------------------------------------


def test_adapter_ha_state_bare_state_string():
    req = adapter_ha_state("homeassistant/binary_sensor/front_door/state", "on")
    assert isinstance(req, NotificationRequest)
    assert req.message == "front door is on"
    assert req.source == "ha:binary_sensor.front_door"
    # no device_class known → default urgency
    assert req.urgency == "medium"


def test_adapter_ha_state_friendly_name_and_device_class_from_json():
    payload = json.dumps({
        "state": "wet",
        "attributes": {"friendly_name": "Basement Leak", "device_class": "moisture"},
    })
    req = adapter_ha_state("homeassistant/binary_sensor/basement/state", payload)
    assert req.message == "Basement Leak is wet"
    assert req.urgency == "high"          # moisture (leak) → high
    assert req.source == "ha:binary_sensor.basement"


def test_adapter_ha_state_safety_class_is_critical():
    payload = json.dumps({
        "state": "detected",
        "attributes": {"friendly_name": "Kitchen Smoke", "device_class": "smoke"},
    })
    req = adapter_ha_state("homeassistant/binary_sensor/kitchen_smoke/state", payload)
    assert req.urgency == "critical"      # bypasses quiet mode downstream
    assert req.message == "Kitchen Smoke is detected"


def test_adapter_ha_state_empty_state_dropped():
    assert adapter_ha_state("homeassistant/sensor/x/state", "") is None
    assert adapter_ha_state("homeassistant/sensor/x/state", "   ") is None


def test_adapter_ha_state_too_short_topic_dropped():
    assert adapter_ha_state("homeassistant/state", "on") is None


# ---- adapter: raw_json --------------------------------------------------


def test_adapter_raw_json_passthrough_valid():
    payload = json.dumps({"message": "Deploy finished", "urgency": "low",
                          "source": "agent:ci"})
    req = adapter_raw_json("reachy/raw", payload)
    assert req.message == "Deploy finished"
    assert req.urgency == "low"
    assert req.source == "agent:ci"       # explicit source preserved


def test_adapter_raw_json_stamps_source_from_topic_when_missing():
    payload = json.dumps({"message": "hi"})
    req = adapter_raw_json("reachy/raw", payload)
    assert req.message == "hi"
    assert req.source == "mqtt:reachy/raw"


def test_adapter_raw_json_rejects_garbage():
    # not JSON at all
    assert adapter_raw_json("reachy/raw", "not json{{{") is None
    # JSON but not an object
    assert adapter_raw_json("reachy/raw", "[1,2,3]") is None
    # JSON object but missing required `message` (min_length=1)
    assert adapter_raw_json("reachy/raw", json.dumps({"title": "x"})) is None
    # empty message rejected by the model
    assert adapter_raw_json("reachy/raw", json.dumps({"message": ""})) is None
    # empty payload
    assert adapter_raw_json("reachy/raw", "") is None


# ---- adapter: plain_text ------------------------------------------------


def test_adapter_plain_text_maps_whole_payload():
    req = adapter_plain_text("sensors/doorbell", "Someone is at the door")
    assert req.message == "Someone is at the door"
    assert req.source == "mqtt:sensors/doorbell"


def test_adapter_plain_text_empty_dropped():
    assert adapter_plain_text("sensors/x", "") is None
    assert adapter_plain_text("sensors/x", "  ") is None


# ---- per-source throttle ------------------------------------------------


def test_throttle_suppresses_second_within_window():
    th = sub_mod._SourceThrottle(window_s=300.0)
    assert th.allow("ha:sensor.a", now=1000.0) is True
    # 2nd within 300s window → suppressed
    assert th.allow("ha:sensor.a", now=1100.0) is False
    # a DIFFERENT source is independent
    assert th.allow("ha:sensor.b", now=1100.0) is True
    # after the window passes, the first source is allowed again
    assert th.allow("ha:sensor.a", now=1000.0 + 301.0) is True


def test_throttle_zero_window_disables():
    th = sub_mod._SourceThrottle(window_s=0.0)
    assert th.allow("s", now=1.0) is True
    assert th.allow("s", now=1.0) is True


# ---- subscriber dispatch ------------------------------------------------


class _Recorder:
    """Captures (req, source) pairs the subscriber would enqueue."""
    def __init__(self):
        self.calls: list[tuple[NotificationRequest, str | None]] = []

    def __call__(self, req, source=None):
        self.calls.append((req, source))
        return {"id": "fake", "source": source}


def _sub(topic_map, *, rec=None, throttle_s=300.0):
    rec = rec or _Recorder()
    s = MQTTSubscriber(topic_map, enqueue_fn=rec, throttle_s=throttle_s)
    return s, rec


def test_dispatch_routes_via_adapter_table_and_enqueues():
    s, rec = _sub({"homeassistant/+/+/state": "ha_state"})
    out = s.dispatch("homeassistant/binary_sensor/door/state", "on")
    assert out is not None
    assert len(rec.calls) == 1
    req, source = rec.calls[0]
    assert req.message == "door is on"
    assert source == "ha:binary_sensor.door"


def test_dispatch_plain_text_via_table():
    s, rec = _sub({"sensors/doorbell": "plain_text"})
    s.dispatch("sensors/doorbell", "Ring ring")
    assert rec.calls[0][0].message == "Ring ring"
    assert rec.calls[0][1] == "mqtt:sensors/doorbell"


def test_dispatch_unknown_topic_dropped_safely():
    s, rec = _sub({"homeassistant/+/+/state": "ha_state"})
    # topic not matched by any configured pattern
    assert s.dispatch("some/other/topic", "payload") is None
    assert rec.calls == []
    assert s.status()["counts"]["no_adapter"] == 1


def test_dispatch_unknown_adapter_name_dropped_safely():
    # configured adapter name doesn't exist in the registry
    s, rec = _sub({"reachy/x": "does_not_exist"})
    assert s.dispatch("reachy/x", "payload") is None
    assert rec.calls == []
    assert s.status()["counts"]["no_adapter"] == 1


def test_dispatch_adapter_returns_none_is_dropped():
    # ha_state on an empty state returns None → dropped, not enqueued
    s, rec = _sub({"homeassistant/+/+/state": "ha_state"})
    assert s.dispatch("homeassistant/sensor/x/state", "") is None
    assert rec.calls == []
    assert s.status()["counts"]["dropped"] == 1


def test_dispatch_throttle_suppresses_second():
    s, rec = _sub({"homeassistant/+/+/state": "ha_state"}, throttle_s=300.0)
    s.dispatch("homeassistant/sensor/temp/state", "20")
    s.dispatch("homeassistant/sensor/temp/state", "21")  # same source, throttled
    assert len(rec.calls) == 1
    assert s.status()["counts"]["enqueued"] == 1
    assert s.status()["counts"]["throttled"] == 1


def test_dispatch_adapter_raising_is_swallowed():
    register_adapter("boom", lambda t, p: (_ for _ in ()).throw(RuntimeError("x")),
                     overwrite=True)
    try:
        s, rec = _sub({"reachy/boom": "boom"})
        assert s.dispatch("reachy/boom", "payload") is None  # no crash
        assert rec.calls == []
        assert s.status()["counts"]["dropped"] == 1
    finally:
        sub_mod.ADAPTERS.pop("boom", None)


def test_dispatch_first_match_wins_in_order():
    # Two patterns both match the same concrete topic; insertion order
    # decides. plain_text first → plain_text adapter is used.
    s, rec = _sub({"reachy/#": "plain_text", "reachy/raw": "raw_json"})
    s.dispatch("reachy/raw", "hello")
    assert rec.calls[0][0].message == "hello"  # plain_text, not raw_json


# ---- status snapshot ----------------------------------------------------


def test_status_lists_topics_and_recent_events():
    s, rec = _sub({"sensors/doorbell": "plain_text"})
    s.dispatch("sensors/doorbell", "Ring")
    st = s.status()
    assert {"pattern": "sensors/doorbell", "adapter": "plain_text"} in st["topics"]
    assert "plain_text" in st["adapters_available"]
    assert st["counts"]["enqueued"] == 1
    # last event recorded under the matched pattern
    recent = st["recent"]["sensors/doorbell"]
    assert recent[-1]["outcome"] == "enqueued"
    assert recent[-1]["topic"] == "sensors/doorbell"


# ---- register_adapter guard --------------------------------------------


def test_register_adapter_refuses_clobber_without_overwrite():
    with pytest.raises(ValueError):
        register_adapter("ha_state", lambda t, p: None)
    # overwrite=True is allowed, then restore the original
    original = sub_mod.ADAPTERS["ha_state"]
    try:
        register_adapter("ha_state", lambda t, p: None, overwrite=True)
        assert sub_mod.ADAPTERS["ha_state"]("x", "y") is None
    finally:
        sub_mod.ADAPTERS["ha_state"] = original


# ---- spawn gating: default behaviour unchanged --------------------------


def test_spawn_default_subscriber_none_when_no_topics(monkeypatch):
    monkeypatch.delenv("REACHY_MQTT_SUB_TOPICS", raising=False)
    assert spawn_default_subscriber() is None


def test_spawn_default_subscriber_none_when_blank(monkeypatch):
    monkeypatch.setenv("REACHY_MQTT_SUB_TOPICS", "   ")
    assert spawn_default_subscriber() is None


def test_spawn_default_subscriber_none_when_host_unset(monkeypatch):
    monkeypatch.setenv("REACHY_MQTT_SUB_TOPICS", "reachy/raw=plain_text")
    monkeypatch.delenv("REACHY_MQTT_SUB_HOST", raising=False)
    monkeypatch.delenv("MQTT_HOST", raising=False)
    assert spawn_default_subscriber() is None


# ---- subscriber lifecycle with a fake paho client -----------------------


class _FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode()


class _FakeMQTTClient:
    """Stub paho client: records subscribes, fires on_connect synchronously,
    and lets a test deliver a message."""
    def __init__(self, client_id=None):
        self.client_id = client_id
        self.connected = False
        self.subscriptions: list[str] = []
        self.on_connect = None
        self.on_message = None
        self.on_disconnect = None

    def username_pw_set(self, u, p):
        pass

    def connect(self, host, port, keepalive=60):
        self.connected = True
        if self.on_connect:
            self.on_connect(self, None, None, 0)

    def disconnect(self):
        self.connected = False

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def subscribe(self, topic, qos=0):
        self.subscriptions.append(topic)

    def deliver_message(self, topic, payload):
        if self.on_message:
            self.on_message(self, None, _FakeMessage(topic, payload))


def test_connect_subscribes_to_configured_patterns():
    holder = {}

    def factory(client_id=None):
        c = _FakeMQTTClient(client_id=client_id)
        holder["client"] = c
        return c

    rec = _Recorder()
    s = MQTTSubscriber(
        {"homeassistant/+/+/state": "ha_state", "reachy/raw": "raw_json"},
        enqueue_fn=rec,
        client_factory=factory,
        host="test-broker.example",
    )
    assert s.connect(timeout_s=1.0) is True
    client = holder["client"]
    assert set(client.subscriptions) == {"homeassistant/+/+/state", "reachy/raw"}
    assert s.status()["connected"] is True


def test_on_message_flows_through_to_enqueue():
    holder = {}

    def factory(client_id=None):
        c = _FakeMQTTClient(client_id=client_id)
        holder["client"] = c
        return c

    rec = _Recorder()
    s = MQTTSubscriber(
        {"homeassistant/+/+/state": "ha_state"},
        enqueue_fn=rec,
        client_factory=factory,
        host="test-broker.example",
    )
    assert s.connect(timeout_s=1.0) is True
    holder["client"].deliver_message(
        "homeassistant/binary_sensor/door/state", "on"
    )
    assert len(rec.calls) == 1
    assert rec.calls[0][0].message == "door is on"


# ---- M20.14.3 — GET /mqtt/status endpoint -------------------------------


def test_mqtt_status_endpoint_degraded_when_no_subscriber(monkeypatch):
    """No subscriber running in the WebUI process → degraded snapshot that
    still reports the configured env."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server

    monkeypatch.setattr(sub_mod, "_ACTIVE_SUBSCRIBER", None)
    monkeypatch.setenv(
        "REACHY_MQTT_SUB_TOPICS", "homeassistant/+/+/state=ha_state"
    )
    client = TestClient(server.app)
    r = client.get("/mqtt/status")
    assert r.status_code == 200
    body = r.json()
    assert body["running"] is False
    assert {"pattern": "homeassistant/+/+/state", "adapter": "ha_state"} in body["topics"]
    assert "ha_state" in body["adapters_available"]


def test_mqtt_status_endpoint_live_when_subscriber_active(monkeypatch):
    """A live subscriber in-process → endpoint returns its real snapshot
    including counters."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server

    rec = _Recorder()
    s = MQTTSubscriber(
        {"sensors/doorbell": "plain_text"}, enqueue_fn=rec, throttle_s=300.0
    )
    s.dispatch("sensors/doorbell", "Ring")
    monkeypatch.setattr(sub_mod, "_ACTIVE_SUBSCRIBER", s)

    client = TestClient(server.app)
    r = client.get("/mqtt/status")
    assert r.status_code == 200
    body = r.json()
    assert body["running"] is True
    assert body["counts"]["enqueued"] == 1
    assert {"pattern": "sensors/doorbell", "adapter": "plain_text"} in body["topics"]

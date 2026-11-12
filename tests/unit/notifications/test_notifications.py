"""M20 — contract tests for the HA-compatible notification API."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.notifications import (
    NotificationClassification,
    NotificationQueue,
    NotificationRequest,
    fallback_classification,
)


@pytest.fixture
def q(tmp_path):
    return NotificationQueue(path=tmp_path / "notif.jsonl")


# ---- NotificationRequest validation ---------------------------------------


def test_ha_shape_minimum_message_only():
    """The HA notify.notify shape — message only — must validate."""
    r = NotificationRequest.model_validate({"message": "test"})
    assert r.message == "test"
    assert r.title is None


def test_ha_shape_with_title_and_data():
    r = NotificationRequest.model_validate({
        "message": "Door opened",
        "title": "Front entrance",
        "data": {"camera": "front_cam"},
    })
    assert r.title == "Front entrance"
    assert r.data == {"camera": "front_cam"}


def test_empty_message_rejected():
    with pytest.raises(Exception):
        NotificationRequest.model_validate({"message": ""})


def test_unknown_urgency_rejected():
    with pytest.raises(Exception):
        NotificationRequest.model_validate({"message": "x", "urgency": "extreme"})


def test_extra_fields_ignored():
    """We accept the HA shape; extra fields don't blow up."""
    r = NotificationRequest.model_validate({
        "message": "x",
        "target": "some_target",  # HA uses this; we ignore
        "extra_thing": True,
    })
    assert r.message == "x"


# ---- NotificationQueue persistence ----------------------------------------


def test_enqueue_creates_file_and_assigns_id(q):
    req = NotificationRequest(message="hi")
    item = q.enqueue(req)
    assert item.id
    assert q.path.exists()


def test_peek_undelivered_returns_in_order(q):
    a = q.enqueue(NotificationRequest(message="first"))
    b = q.enqueue(NotificationRequest(message="second"))
    pending = q.peek_undelivered()
    assert [p.id for p in pending] == [a.id, b.id]


def test_mark_delivered_removes_from_pending(q):
    a = q.enqueue(NotificationRequest(message="a"))
    b = q.enqueue(NotificationRequest(message="b"))
    assert q.mark_delivered(a.id) is True
    pending = q.peek_undelivered()
    assert [p.id for p in pending] == [b.id]


def test_mark_delivered_idempotent(q):
    a = q.enqueue(NotificationRequest(message="a"))
    assert q.mark_delivered(a.id) is True
    assert q.mark_delivered(a.id) is False  # already delivered


def test_mark_delivered_unknown_id(q):
    assert q.mark_delivered("not-a-real-id") is False


def test_stats(q):
    q.enqueue(NotificationRequest(message="a"))
    b = q.enqueue(NotificationRequest(message="b"))
    q.enqueue(NotificationRequest(message="c"))
    q.mark_delivered(b.id)
    assert q.stats() == {"total": 3, "pending": 2, "delivered": 1}


def test_empty_queue_stats(q):
    assert q.stats() == {"total": 0, "pending": 0, "delivered": 0}


def test_peek_tolerates_legacy_extra_fields(q):
    """Regression: live curl test caught this — older jsonl rows had a
    `ts` field that QueuedNotification rejected, crashing /notify/pending.
    Loader now filters to known keys and tolerates extras."""
    q.path.parent.mkdir(parents=True, exist_ok=True)
    q.path.write_text(json.dumps({
        "id": "legacy-1",
        "received_at": 1700000000.0,
        "request": {"message": "legacy", "source": "old"},
        "classified": None,
        "delivered": False,
        "delivered_at": None,
        "ts": "extra-from-old-schema",      # legacy field
        "narrator_meta": "some old thing",  # another stray
    }) + "\n")
    pending = q.peek_undelivered()
    assert len(pending) == 1
    assert pending[0].id == "legacy-1"


def test_low_urgency_auto_acks_on_mark_delivered(q):
    """M21 — low/medium urgency auto-ACK at delivery time."""
    a = q.enqueue(NotificationRequest(message="dishwasher done", urgency="low"))
    q.mark_delivered(a.id)
    # The on-disk row should show acknowledged=True
    with q.path.open() as f:
        row = json.loads(f.readline())
    assert row["delivered"] is True
    assert row["acknowledged"] is True


def test_high_urgency_requires_explicit_ack(q):
    """M21 — urgent notifications stay due-for-announce until ACK."""
    a = q.enqueue(NotificationRequest(message="fire", urgency="critical"))
    q.mark_delivered(a.id)
    with q.path.open() as f:
        row = json.loads(f.readline())
    assert row["delivered"] is True
    assert row["acknowledged"] is False  # critical needs explicit ACK


def test_mark_acknowledged_clears_urgent(q):
    a = q.enqueue(NotificationRequest(message="x", urgency="high"))
    q.mark_delivered(a.id)
    assert q.mark_acknowledged(a.id) is True
    with q.path.open() as f:
        row = json.loads(f.readline())
    assert row["acknowledged"] is True


def test_mark_acknowledged_idempotent(q):
    a = q.enqueue(NotificationRequest(message="x", urgency="high"))
    q.mark_delivered(a.id)
    q.mark_acknowledged(a.id)
    assert q.mark_acknowledged(a.id) is False


def test_announce_count_increments_each_delivery(q):
    a = q.enqueue(NotificationRequest(message="x", urgency="critical"))
    q.mark_delivered(a.id)
    # Simulate the subconscious re-announcing on a later idle tick
    # (the impl doesn't auto-reset delivered; the loop would call mark_delivered again
    # ONLY if we explicitly reset — but announce_count tracks the count at first delivery)
    with q.path.open() as f:
        row = json.loads(f.readline())
    assert row["announce_count"] == 1


def test_peek_due_for_announce_returns_urgent_unacked(q):
    """M21 — urgent notifications stay in 'due' until ACKed, so the
    subconscious re-announces them on subsequent idle ticks."""
    a = q.enqueue(NotificationRequest(message="alert", urgency="critical"))
    q.mark_delivered(a.id)
    # Still due (not yet ACK'd)
    due = q.peek_due_for_announce()
    assert any(d.id == a.id for d in due)

    q.mark_acknowledged(a.id)
    due = q.peek_due_for_announce()
    assert not any(d.id == a.id for d in due)


def test_peek_due_for_announce_skips_low_urgency_post_delivery(q):
    """M21 — once a low/medium urgency notification is delivered + auto-ACK'd,
    it shouldn't reappear in 'due'."""
    a = q.enqueue(NotificationRequest(message="status", urgency="low"))
    q.mark_delivered(a.id)
    due = q.peek_due_for_announce()
    assert not any(d.id == a.id for d in due)


def test_peek_due_deduplicates_when_delivered_between_reads(q, monkeypatch):
    """peek_due_for_announce() does two locked reads; a HIGH notification
    delivered between them could appear as both pending (first read) and
    urgent_unacked (second read).  The result must contain it exactly once."""
    import reachy_subconscious_expression_app.notifications.nqueue as _nq

    a = q.enqueue(NotificationRequest(message="fire alert", urgency="high"))

    # Intercept peek_undelivered so we can mark it delivered before the second
    # locked read runs inside peek_due_for_announce.
    orig_undelivered = q.peek_undelivered

    def _deliver_then_return():
        items = orig_undelivered()
        # Simulate delivery happening between the two reads.
        q.mark_delivered(a.id)
        return items

    monkeypatch.setattr(q, "peek_undelivered", _deliver_then_return)
    due = q.peek_due_for_announce()

    ids = [it.id for it in due]
    assert ids.count(a.id) == 1, (
        f"Expected exactly one entry for {a.id!r}, got {ids}"
    )


def test_peek_skips_malformed_rows(q):
    """A row missing required fields should be logged + skipped, not crash."""
    q.path.parent.mkdir(parents=True, exist_ok=True)
    valid = {"id": "good", "received_at": 1.0,
             "request": {"message": "x"},
             "classified": None, "delivered": False, "delivered_at": None}
    q.path.write_text(json.dumps({"id": "missing_fields"}) + "\n"
                      + json.dumps(valid) + "\n")
    pending = q.peek_undelivered()
    assert [p.id for p in pending] == ["good"]


def test_source_is_recorded(q):
    item = q.enqueue(NotificationRequest(message="hi"), source="ha-rest")
    assert item.request["source"] == "ha-rest"


def test_per_request_source_wins(q):
    item = q.enqueue(NotificationRequest(message="hi", source="mqtt"))
    assert item.request["source"] == "mqtt"


# ---- fallback_classification ----------------------------------------------


def test_fallback_uses_urgency_hint_for_intent():
    r = NotificationRequest(message="fire alarm", urgency="critical")
    c = fallback_classification(r)
    assert c.urgency == "critical"
    assert c.intent == "alert"
    assert c.prosody == "serious"


def test_fallback_default_urgency_medium():
    c = fallback_classification(NotificationRequest(message="hello"))
    assert c.urgency == "medium"
    assert c.intent == "inform"


def test_fallback_concatenates_title_into_announcement():
    c = fallback_classification(NotificationRequest(
        message="cycle complete", title="Dishwasher"
    ))
    assert "Dishwasher" in c.spoken_announcement
    assert "cycle complete" in c.spoken_announcement


def test_fallback_truncates_long_message():
    long_msg = "x" * 500
    c = fallback_classification(NotificationRequest(message=long_msg))
    assert len(c.spoken_announcement) <= 240


# ---- REST endpoint --------------------------------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path):
    """Test client with notification queue redirected to a tmp file."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app import notifications as notif_mod
    from reachy_subconscious_expression_app.webui import server

    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", fresh_queue)
    return TestClient(server.app)


def test_post_notify_ha_minimal_shape(client):
    r = client.post("/notify", json={"message": "Door opened"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["id"]
    assert body["pending"] == 1


def test_post_notify_ha_full_shape(client):
    r = client.post("/notify", json={
        "message": "CO2 high",
        "title": "Living room",
        "urgency": "high",
        "data": {"sensor": "co2"},
    })
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True


def test_post_notify_invalid_json(client):
    r = client.post("/notify", content="{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_post_notify_missing_message(client):
    r = client.post("/notify", json={"title": "no body"})
    assert r.status_code == 400
    assert "bad payload" in r.json()["error"]


def test_post_notify_empty_message(client):
    r = client.post("/notify", json={"message": ""})
    assert r.status_code == 400


def test_post_notify_unknown_urgency(client):
    r = client.post("/notify", json={"message": "x", "urgency": "extreme"})
    assert r.status_code == 400


def test_get_pending_lists_unsent(client):
    client.post("/notify", json={"message": "first"})
    client.post("/notify", json={"message": "second", "title": "T"})
    r = client.get("/notify/pending")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert any(it["message"] == "first" for it in body["items"])
    assert any(it["title"] == "T" for it in body["items"])


def test_get_vocabulary_returns_enum_values(client):
    """Clients can discover valid enum values for urgency/intent/prosody so
    they don't get silently downgraded when sending unknown vocabulary
    (e.g. intent='done' or prosody='excited' which a real agent tried)."""
    r = client.get("/notify/vocabulary")
    assert r.status_code == 200
    body = r.json()
    assert body["urgency"] == ["low", "medium", "high", "critical"]
    assert body["intent"] == ["alert", "inform", "celebrate", "reminder", "question", "status"]
    assert body["prosody"] == ["calm", "warm", "energetic", "terse", "serious"]
    # mood_category is optional (added in M20.11) — present iff that milestone shipped
    if "mood_category" in body:
        assert isinstance(body["mood_category"], list) and len(body["mood_category"]) >= 8


def test_no_duplicate_notify_route():
    """Regression: there used to be two @app.post('/notify') handlers
    (M20 JSON-body and the older M22.5 narrator Form-body). FastAPI
    only fires the first one — the second was dead code AND a footgun.
    The narrator endpoint moved to /notify/narrator."""
    from reachy_subconscious_expression_app.webui import server
    notify_handlers = [
        r for r in server.app.routes
        if getattr(r, "path", None) == "/notify"
        and "POST" in getattr(r, "methods", set())
    ]
    assert len(notify_handlers) == 1, \
        f"expected exactly 1 POST /notify route, found {len(notify_handlers)}"


def test_narrator_route_exists_at_renamed_path():
    """The M22.5 narrator endpoint should live at /notify/narrator now."""
    from reachy_subconscious_expression_app.webui import server
    narrator_handlers = [
        r for r in server.app.routes
        if getattr(r, "path", None) == "/notify/narrator"
        and "POST" in getattr(r, "methods", set())
    ]
    assert len(narrator_handlers) == 1


def test_mark_delivered_route_removes_from_pending(client):
    first = client.post("/notify", json={"message": "first"}).json()
    client.post("/notify", json={"message": "second"})
    r = client.post("/notify/mark_delivered", data={"id": first["id"]})
    assert r.json() == {"ok": True, "changed": True}
    pending = client.get("/notify/pending").json()
    assert pending["count"] == 1
    assert pending["items"][0]["message"] == "second"


# ---- /notify/ack route (M21) ----------------------------------------------


def test_ack_route_acks_urgent(client):
    """End-to-end: post urgent, mark delivered, then ACK via the route."""
    posted = client.post("/notify", json={"message": "fire", "urgency": "critical"}).json()
    client.post("/notify/mark_delivered", data={"id": posted["id"]})
    r = client.post("/notify/ack", data={"id": posted["id"]})
    assert r.json() == {"ok": True, "acknowledged": True}


def test_ack_route_no_op_for_unknown_id(client):
    r = client.post("/notify/ack", data={"id": "not-a-real-id"})
    assert r.json() == {"ok": True, "acknowledged": False}


# ---- M21.5 — silent-signaling pattern -------------------------------------


def test_is_urgent_high_and_critical():
    from reachy_subconscious_expression_app.notifications import is_urgent
    assert is_urgent(NotificationRequest(message="x", urgency="high")) is True
    assert is_urgent(NotificationRequest(message="x", urgency="critical")) is True
    assert is_urgent(NotificationRequest(message="x", urgency="low")) is False
    assert is_urgent(NotificationRequest(message="x")) is False


def test_should_signal_silently_for_low_medium():
    from reachy_subconscious_expression_app.notifications import should_signal_silently
    assert should_signal_silently(NotificationRequest(message="x", urgency="low")) is True
    assert should_signal_silently(NotificationRequest(message="x", urgency="medium")) is True


def test_should_announce_for_high_critical():
    from reachy_subconscious_expression_app.notifications import should_signal_silently
    assert should_signal_silently(NotificationRequest(message="x", urgency="high")) is False
    assert should_signal_silently(NotificationRequest(message="x", urgency="critical")) is False


def test_should_default_to_silent_when_urgency_missing():
    """Default urgency is 'medium', so default behavior is silent."""
    from reachy_subconscious_expression_app.notifications import should_signal_silently
    assert should_signal_silently(NotificationRequest(message="x")) is True


def test_explicit_high_urgency_not_silenced_by_low_classified():
    """A sender-explicit 'high' urgency must NOT be silenced by an LLM
    classification of 'low'. effective_urgency takes the higher-ranked value,
    so 'high' wins and the notification announces via TTS."""
    from reachy_subconscious_expression_app.notifications import should_signal_silently
    from reachy_subconscious_expression_app.notifications.models import (
        NotificationClassification,
    )
    cls_low = NotificationClassification(
        urgency="low", intent="inform", spoken_announcement="Some info.")
    req = NotificationRequest(message="security alert", urgency="high")
    assert should_signal_silently(req, classified=cls_low) is False, (
        "sender-explicit high urgency must survive LLM classification of low"
    )


def test_classified_high_promotes_silent_to_announce():
    """A sender-silent notification (no urgency) classified 'high' by the LLM
    must NOT be silent — effective_urgency promotes it to 'high' → TTS."""
    from reachy_subconscious_expression_app.notifications import should_signal_silently
    from reachy_subconscious_expression_app.notifications.models import (
        NotificationClassification,
    )
    cls_high = NotificationClassification(
        urgency="high", intent="alert", spoken_announcement="Attention!")
    req = NotificationRequest(message="something happened")  # no urgency
    assert should_signal_silently(req, classified=cls_high) is False, (
        "a classified-high notification (no sender urgency) must not be silenced"
    )


def test_primitive_for_silent_signal_by_intent():
    from reachy_subconscious_expression_app.notifications import (
        primitive_for_silent_signal, NotificationClassification,
    )
    cases = [
        ("reminder", "thoughtful1"),
        ("status", "thoughtful1"),
        ("inform", "curious1"),
        ("question", "curious1"),
        ("celebrate", "cheerful1"),
    ]
    for intent, expected in cases:
        c = NotificationClassification(
            urgency="low", intent=intent, spoken_announcement="x",
        )
        assert primitive_for_silent_signal(NotificationRequest(message="x"), c) == expected


def test_primitive_for_silent_signal_default_intent_is_inform():
    """No classification provided → default intent='inform' → curious1."""
    from reachy_subconscious_expression_app.notifications import primitive_for_silent_signal
    assert primitive_for_silent_signal(NotificationRequest(message="x")) == "curious1"


def test_primitive_for_silent_signal_unknown_intent_falls_back_to_welcoming1():
    """If a classification carries an intent not in our silent map, fall back.
    'alert' isn't in the silent map because alerts always announce loudly."""
    from reachy_subconscious_expression_app.notifications import (
        primitive_for_silent_signal, NotificationClassification,
    )
    c = NotificationClassification(urgency="low", intent="alert", spoken_announcement="x")
    assert primitive_for_silent_signal(NotificationRequest(message="x"), c) == "welcoming1"


def test_pre_prompt_roundtrip(tmp_path):
    from reachy_subconscious_expression_app.notifications import (
        append_pre_prompt_entry, consume_pre_prompt,
    )
    p = tmp_path / "pending.jsonl"
    append_pre_prompt_entry(NotificationRequest(message="cycle done"), path=p)
    append_pre_prompt_entry(NotificationRequest(message="package arrived", title="Front door"), path=p)
    rows = consume_pre_prompt(path=p)
    assert len(rows) == 2
    assert rows[0]["message"] == "cycle done"
    assert rows[1]["title"] == "Front door"
    # one-shot: second call returns empty + file is gone
    assert consume_pre_prompt(path=p) == []


def test_consume_missing_file_returns_empty(tmp_path):
    from reachy_subconscious_expression_app.notifications import consume_pre_prompt
    assert consume_pre_prompt(path=tmp_path / "no.jsonl") == []


def test_format_pre_prompt_block_empty_returns_empty():
    from reachy_subconscious_expression_app.notifications import format_pre_prompt_block
    assert format_pre_prompt_block([]) == ""


def test_format_pre_prompt_block_includes_entries():
    from reachy_subconscious_expression_app.notifications import format_pre_prompt_block
    out = format_pre_prompt_block([
        {"urgency": "low", "title": "Dishwasher", "message": "cycle done"},
        {"urgency": "medium", "message": "package arrived"},
    ])
    assert "Pending notifications" in out
    assert "Dishwasher" in out
    assert "package arrived" in out
    assert "Lead with the most relevant" in out


def test_format_pre_prompt_caps_at_10_entries():
    from reachy_subconscious_expression_app.notifications import format_pre_prompt_block
    rows = [{"urgency": "low", "message": f"msg{i}"} for i in range(20)]
    out = format_pre_prompt_block(rows)
    # Only last 10 should be present
    assert "msg19" in out
    assert "msg9" not in out


# ---- M20.5 — env-aware default_queue() picker ----------------------------
#
# Three cases per spec: unset → JSONL; set + connect success → MQTT; set +
# connect failure → JSONL fallback with a WARN log. Each test resets the
# singleton before AND after so it can't leak into siblings.


@pytest.fixture
def reset_default_queue():
    """Force `default_queue()` to re-pick on next call, both before and
    after the test runs. Prevents singleton bleed between tests."""
    from reachy_subconscious_expression_app.notifications import (
        _reset_default_queue_for_testing,
    )
    _reset_default_queue_for_testing()
    yield
    _reset_default_queue_for_testing()


def test_mqtt_host_unset_is_empty(monkeypatch):
    from reachy_subconscious_expression_app.notifications import mqtt
    monkeypatch.delenv("MQTT_HOST", raising=False)
    assert mqtt.mqtt_host() == ""


def test_default_queue_uses_jsonl_when_mqtt_host_unset(
    monkeypatch, reset_default_queue
):
    """The legacy default — no MQTT_HOST — must return a JSONL queue.
    Locks in the no-regression contract for the 105 existing tests."""
    from reachy_subconscious_expression_app.notifications import (
        NotificationQueue,
        default_queue,
    )

    monkeypatch.delenv("MQTT_HOST", raising=False)
    q = default_queue()
    assert isinstance(q, NotificationQueue)
    # And the singleton is sticky — second call returns the same instance.
    assert default_queue() is q


def test_default_queue_picks_mqtt_when_host_set_and_connect_succeeds(
    monkeypatch, reset_default_queue
):
    """MQTT_HOST set + connect() returns True → MQTT queue is selected
    and cached as the singleton."""
    from reachy_subconscious_expression_app.notifications import mqtt
    from reachy_subconscious_expression_app.notifications import default_queue

    monkeypatch.setenv("MQTT_HOST", "test-broker.example")

    # Patch connect() to a no-op success — avoids any real network.
    monkeypatch.setattr(
        mqtt.MQTTNotificationQueue, "connect",
        lambda self, timeout_s=5.0: True,
    )
    # And stub the paho Client so __init__ doesn't try to import/run paho
    # for real — keeps the test hermetic on machines without paho-mqtt.
    class _StubClient:
        def __init__(self, client_id=None):
            self.on_connect = self.on_message = self.on_disconnect = None
        def username_pw_set(self, *a, **kw): pass
        def connect(self, *a, **kw): pass
        def disconnect(self): pass
        def loop_start(self): pass
        def loop_stop(self): pass
        def publish(self, *a, **kw): pass
        def subscribe(self, *a, **kw): pass

    # Swap mqtt.Client in the imported paho module so the queue's
    # `self._client_factory or mqtt.Client` resolves to our stub.
    import paho.mqtt.client as paho_client_mod
    monkeypatch.setattr(paho_client_mod, "Client", _StubClient)

    q = default_queue()
    assert isinstance(q, mqtt.MQTTNotificationQueue)
    # Singleton sticky
    assert default_queue() is q


def test_default_queue_falls_back_to_jsonl_when_mqtt_connect_fails(
    monkeypatch, reset_default_queue, caplog
):
    """MQTT_HOST set + connect() returns False → JSONL fallback + WARN log.
    This is the resilience contract: a dead broker must NOT brick the
    robot."""
    import logging as _logging
    from reachy_subconscious_expression_app.notifications import mqtt
    from reachy_subconscious_expression_app.notifications import (
        NotificationQueue,
        default_queue,
    )

    monkeypatch.setenv("MQTT_HOST", "unreachable.invalid")

    # connect() returns False (the spec'd "soft failure" signal).
    monkeypatch.setattr(
        mqtt.MQTTNotificationQueue, "connect",
        lambda self, timeout_s=5.0: False,
    )
    # Stub paho.Client so __init__ doesn't fail on missing paho-mqtt or try
    # to network. Same shape as the success-case stub.
    class _StubClient:
        def __init__(self, client_id=None):
            self.on_connect = self.on_message = self.on_disconnect = None
        def username_pw_set(self, *a, **kw): pass
        def connect(self, *a, **kw): pass
        def disconnect(self): pass
        def loop_start(self): pass
        def loop_stop(self): pass
        def publish(self, *a, **kw): pass
        def subscribe(self, *a, **kw): pass

    import paho.mqtt.client as paho_client_mod
    monkeypatch.setattr(paho_client_mod, "Client", _StubClient)

    with caplog.at_level(_logging.WARNING, logger="notifications"):
        q = default_queue()

    assert isinstance(q, NotificationQueue)
    assert not isinstance(q, mqtt.MQTTNotificationQueue)
    # WARN must mention the fallback so on-call operators can spot it.
    fallback_warns = [
        r for r in caplog.records
        if r.levelno == _logging.WARNING and "falling back to JSONL" in r.message
    ]
    assert fallback_warns, (
        f"expected a fallback WARN log; got: "
        f"{[(r.levelname, r.message) for r in caplog.records]}"
    )


# ---- M24 fix (bug 11) — terminal-row compaction / retention --------------
#
# The JSONL queue used to be append-only: _rewrite() flipped flags but always
# rewrote the SAME line count and never reclaimed a fully-resolved row, so the
# file grew without bound on the SD card and every drain tick re-read the whole
# file. These tests pin the new behaviour: fully-resolved (delivered AND
# acknowledged) rows beyond REACHY_NOTIFY_HISTORY_MAX are pruned on the next
# _rewrite(), while pending and delivered-but-unacked rows are ALWAYS retained
# and the queue API is unchanged. They FAIL on the pre-fix (no-compaction) code.


def _seed_rows(q, rows: list[dict]) -> None:
    """Write raw JSONL rows directly to the queue file (bypassing enqueue)."""
    q.path.parent.mkdir(parents=True, exist_ok=True)
    q.path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _terminal_row(i: int, *, ack_at: float | None = None) -> dict:
    """A fully-resolved (delivered + acknowledged) low-urgency history row."""
    t = 1_700_000_000.0 + i
    return {
        "id": f"term-{i}",
        "received_at": t,
        "request": {"message": f"done {i}", "urgency": "low", "source": "test"},
        "classified": None,
        "delivered": True,
        "delivered_at": t,
        "acknowledged": True,
        "acknowledged_at": ack_at if ack_at is not None else t,
        "announce_count": 1,
        "burnedin": False,
    }


def _read_ids(q) -> list[str]:
    return [
        json.loads(l)["id"]
        for l in q.path.read_text().splitlines() if l.strip()
    ]


def test_terminal_rows_beyond_cap_are_pruned(q, monkeypatch):
    """Fully-resolved rows beyond REACHY_NOTIFY_HISTORY_MAX are dropped on the
    next _rewrite(), keeping only the most-recent `cap` of them. FAILS pre-fix
    (the file never shrinks)."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "5")
    # 20 terminal history rows already on disk + one fresh pending row.
    _seed_rows(q, [_terminal_row(i) for i in range(20)])
    fresh = q.enqueue(NotificationRequest(message="please ack me", urgency="high"))

    # Any _rewrite triggers compaction. Deliver the fresh urgent one (stays
    # non-terminal because high needs an explicit ACK).
    assert q.mark_delivered(fresh.id) is True

    ids = _read_ids(q)
    # Exactly the 5 most-recent terminal rows survive, plus the pending one.
    assert ids == ["term-15", "term-16", "term-17", "term-18", "term-19", fresh.id]


def test_pending_rows_always_retained_even_past_cap(q, monkeypatch):
    """A tiny cap must NEVER drop pending (undelivered) rows — only terminal
    history is reclaimable. FAILS pre-fix only in spirit; here it guards the
    compaction predicate against ever touching pending rows."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "1")
    # 10 terminal + 3 genuinely-pending rows, interleaved.
    rows: list[dict] = []
    for i in range(10):
        rows.append(_terminal_row(i))
    pending_ids = []
    for j in range(3):
        pid = f"pending-{j}"
        pending_ids.append(pid)
        rows.append({
            "id": pid,
            "received_at": 1_700_001_000.0 + j,
            "request": {"message": f"todo {j}", "urgency": "medium"},
            "classified": None,
            "delivered": False,
            "delivered_at": None,
        })
    _seed_rows(q, rows)

    # Trigger compaction via a no-op mark on an unknown id.
    q.mark_delivered("no-such-id")

    surviving = _read_ids(q)
    # All 3 pending rows survive...
    for pid in pending_ids:
        assert pid in surviving, f"pending row {pid} was pruned!"
    # ...and peek_undelivered still returns exactly them, in order.
    assert [p.id for p in q.peek_undelivered()] == pending_ids
    # Only 1 terminal row kept (the most recent).
    assert surviving.count("term-9") == 1
    assert "term-0" not in surviving


def test_critical_burned_in_rows_are_never_pruned(q, monkeypatch):
    """CRITICAL burned-in rows must survive even an aggressive count cap so
    the user can still ACK a fire/CO/leak alarm after the re-announce limit."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "1")
    rows: list[dict] = [_terminal_row(i) for i in range(8)]
    rows.append({
        "id": "critical-unacked",
        "received_at": 1_700_002_000.0,
        "request": {"message": "fire alarm", "urgency": "critical"},
        "classified": None,
        "delivered": True,
        "delivered_at": 1_700_002_000.0,
        "acknowledged": False,
        "acknowledged_at": None,
        "announce_count": 3,
        "burnedin": True,
    })
    _seed_rows(q, rows)

    q.mark_delivered("no-such-id")  # trigger compaction

    surviving = _read_ids(q)
    assert "critical-unacked" in surviving, \
        "a CRITICAL burned-in row was pruned before ACK — fire alarm lost"
    assert q.mark_acknowledged("critical-unacked") is True


def test_high_burned_in_rows_are_reclaimed_by_compaction(q, monkeypatch):
    """HIGH burned-in rows are terminal (reclaimable) once the re-announce cap
    is hit: they will never be surfaced again by peek_*, so compaction can
    prune them to bound file growth.  CRITICAL rows are exempt (see above)."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "1")
    # Put the burned-in HIGH row FIRST (oldest) so with cap=1 it is the one
    # that gets evicted, not one of the 8 regular terminal rows after it.
    rows: list[dict] = [{
        "id": "high-burnedin",
        "received_at": 1_700_001_000.0,
        "request": {"message": "door forced", "urgency": "high"},
        "classified": None,
        "delivered": True,
        "delivered_at": 1_700_001_000.0,
        "acknowledged": False,
        "acknowledged_at": None,
        "announce_count": 3,
        "burnedin": True,
    }]
    rows.extend(_terminal_row(i) for i in range(8))
    _seed_rows(q, rows)

    q.mark_delivered("no-such-id")  # trigger compaction

    surviving = _read_ids(q)
    assert "high-burnedin" not in surviving, (
        "a HIGH burned-in row survived aggressive compaction — "
        "unbounded growth not fixed"
    )


def test_compaction_keeps_most_recent_terminal_rows(q, monkeypatch):
    """Retention is most-recent-wins (by arrival/file order): the survivors
    are the newest terminal rows, not the oldest."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "3")
    _seed_rows(q, [_terminal_row(i) for i in range(12)])
    q.mark_delivered("no-such-id")  # trigger compaction
    assert _read_ids(q) == ["term-9", "term-10", "term-11"]


def test_age_cap_prunes_old_terminal_rows(q, monkeypatch):
    """With REACHY_NOTIFY_HISTORY_MAX_AGE_S set, terminal rows older than the
    cap are pruned even when the count cap alone would keep them."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "100")  # count cap not binding
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX_AGE_S", "1000")
    now = 2_000_000_000.0
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.notifications.nqueue.time.time",
        lambda: now,
    )
    rows = [
        _terminal_row(0, ack_at=now - 5000),   # old → pruned
        _terminal_row(1, ack_at=now - 5000),   # old → pruned
        _terminal_row(2, ack_at=now - 10),     # fresh → kept
    ]
    _seed_rows(q, rows)
    q.mark_delivered("no-such-id")  # trigger compaction
    assert _read_ids(q) == ["term-2"]


def test_compaction_disabled_when_cap_zero(q, monkeypatch):
    """REACHY_NOTIFY_HISTORY_MAX=0 disables the count cap; with no age cap the
    file is left intact (opt-out escape hatch)."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "0")
    monkeypatch.delenv("REACHY_NOTIFY_HISTORY_MAX_AGE_S", raising=False)
    _seed_rows(q, [_terminal_row(i) for i in range(7)])
    q.mark_delivered("no-such-id")  # would compact if enabled
    assert _read_ids(q) == [f"term-{i}" for i in range(7)]


def test_compaction_preserves_queue_api_and_stats(q, monkeypatch):
    """End-to-end: with compaction on, the public API (mark_*, peek_*, stats)
    reports exactly the live state and the idempotency contract still holds."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "2")
    # Seed 6 terminal history rows...
    _seed_rows(q, [_terminal_row(i) for i in range(6)])
    # ...then drive a real notification through its whole lifecycle.
    a = q.enqueue(NotificationRequest(message="alert", urgency="critical"))
    # Pending shows exactly the new one.
    assert [p.id for p in q.peek_undelivered()] == [a.id]
    assert q.mark_delivered(a.id) is True       # triggers compaction
    # Critical stays due-for-announce until ACK, even after compaction.
    assert any(d.id == a.id for d in q.peek_due_for_announce())
    assert q.mark_acknowledged(a.id) is True     # triggers compaction again
    assert not any(d.id == a.id for d in q.peek_due_for_announce())
    # Idempotency contract preserved across compactions.
    assert q.mark_acknowledged(a.id) is False
    # Terminal history stayed bounded to the cap throughout. After the final
    # ACK, `a` itself is terminal history (delivered+acked) and counts toward
    # the cap, so by most-recent-file-order the survivors are [term-5, a].
    assert _read_ids(q) == ["term-5", a.id]


def test_compact_terminal_bounds_narrator_history(monkeypatch, tmp_path):
    """Wave-2 QA fix: POST /notify/narrator rows (id-less, never delivered+acked,
    so never 'terminal') are bounded as their OWN class so notifications.jsonl
    can't grow without limit (the bug11 fix's own contract named this writer)."""
    monkeypatch.setenv("REACHY_NOTIFY_HISTORY_MAX", "2")
    q = NotificationQueue(path=tmp_path / "unused-narrator.jsonl")
    narrator = [{"ts": 1.0 + i, "title": "n%d" % i, "aphorism": "a", "desire_ids": []}
                for i in range(4)]
    rewritten = [json.dumps(d) for d in narrator]
    kept = q._compact_terminal(rewritten, list(narrator))
    joined = "\n".join(kept)
    assert len(kept) == 2                            # 4 narrator rows -> cap 2
    assert "n0" not in joined and "n1" not in joined  # oldest dropped
    assert "n3" in joined                            # most-recent kept


def test_peek_undelivered_skips_narrator_history_silently(tmp_path, caplog):
    """Wave-2 QA fix: narrator-history rows are skipped SILENTLY (no per-tick
    'malformed notification row' warning) and never surface as pending."""
    import logging

    qpath = tmp_path / "narr.jsonl"
    narrator = {"ts": 1.0, "title": "x", "aphorism": "a", "desire_ids": []}
    pending = {"id": "abc123", "received_at": 1.0,
               "request": {"message": "hi", "source": "rest"}}
    qpath.write_text(json.dumps(narrator) + "\n" + json.dumps(pending) + "\n")
    q = NotificationQueue(path=qpath)

    with caplog.at_level(logging.WARNING):
        out = q.peek_undelivered()

    assert [n.id for n in out] == ["abc123"]     # narrator skipped, pending returned
    assert "malformed" not in caplog.text         # no warning spam for narrator rows


# ---- M24 QA 2026-06-10 findings 2/3/6/7 pinning tests ------------------------


def test_queue_locked_creates_sidecar_flock_file(tmp_path):
    """Finding 2: the queue serialises across PROCESSES via an flock on a
    sidecar file (M72 pattern ported from DesiresQueue), not just a
    threading.Lock the other process can't see."""
    q = NotificationQueue(path=tmp_path / "n.jsonl")
    q.enqueue(NotificationRequest(message="x", source="t"))
    assert (tmp_path / "n.jsonl.lock").exists()


def test_rewrite_is_atomic_no_tmp_leftover(tmp_path):
    """Finding 2: _rewrite must atomically replace (tmp+rename), never
    truncate in place, and must not leave the tmp file behind."""
    q = NotificationQueue(path=tmp_path / "n.jsonl")
    item = q.enqueue(NotificationRequest(message="x", urgency="low", source="t"))
    assert q.mark_delivered(item.id) is True
    assert not (tmp_path / "n.jsonl.tmp").exists()
    rows = [json.loads(l) for l in q.path.read_text().splitlines() if l.strip()]
    assert rows and rows[0]["delivered"] is True


def test_concurrent_append_during_rewrite_not_lost(tmp_path):
    """Finding 2 (the actual loss mode): an enqueue from 'another process'
    (here: a second queue instance on another thread, distinct fds — flock
    blocks the same way) landing while a rewrite is in flight must survive.
    Pre-fix, read_text→write_text overwrote the appended row."""
    import threading as _t

    q1 = NotificationQueue(path=tmp_path / "n.jsonl")
    q2 = NotificationQueue(path=tmp_path / "n.jsonl")
    item = q1.enqueue(NotificationRequest(message="first", urgency="low",
                                          source="t"))

    stop = _t.Event()
    appended: list[str] = []

    def hammer_appends():
        i = 0
        while not stop.is_set() and i < 50:
            it = q2.enqueue(NotificationRequest(
                message=f"burst-{i}", source="t2"))
            appended.append(it.id)
            i += 1

    t = _t.Thread(target=hammer_appends)
    t.start()
    for _ in range(20):
        q1.mark_delivered(item.id)      # each call is a full rewrite
    stop.set()
    t.join(timeout=10)

    ids_on_disk = {json.loads(l)["id"]
                   for l in q1.path.read_text().splitlines() if l.strip()}
    missing = [i for i in appended if i not in ids_on_disk]
    assert not missing, f"lost {len(missing)}/{len(appended)} concurrent appends"


def test_stats_skips_narrator_history_rows(tmp_path):
    """Finding 6: narrator broadcast-history rows share the file but must
    not inflate the `pending` count POST /notify returns."""
    q = NotificationQueue(path=tmp_path / "n.jsonl")
    q.enqueue(NotificationRequest(message="real", source="t"))
    with q.path.open("a") as f:
        f.write(json.dumps({"ts": 1.0, "title": "tale", "body": "…",
                            "urgency": "low", "aphorism": "x",
                            "desire_ids": []}) + "\n")
    st = q.stats()
    assert st["total"] == 1
    assert st["pending"] == 1


def test_consume_pre_prompt_does_not_drop_concurrent_append(tmp_path, monkeypatch):
    """Finding 3: consume renames FIRST then reads the snapshot — an entry
    appended after the rename lands in a fresh file and survives for the
    next consume (pre-fix, read-then-unlink deleted it unread)."""
    from reachy_subconscious_expression_app.notifications import silent

    p = tmp_path / "pre-prompts.jsonl"
    req = NotificationRequest(message="early", urgency="low", source="t")
    silent.append_pre_prompt_entry(req, None, path=p)

    real_read = Path.read_text

    def read_then_append(self, *a, **kw):
        out = real_read(self, *a, **kw)
        if self.suffix.endswith(".consuming"):
            # Simulate the drainer appending mid-consume (post-rename).
            silent.append_pre_prompt_entry(
                NotificationRequest(message="late", urgency="low", source="t"),
                None, path=p)
        return out

    monkeypatch.setattr(Path, "read_text", read_then_append)
    first = silent.consume_pre_prompt(path=p)
    monkeypatch.undo()
    assert [r["message"] for r in first] == ["early"]
    second = silent.consume_pre_prompt(path=p)
    assert [r["message"] for r in second] == ["late"]


def test_set_quiet_window_atomic_no_tmp_leftover(tmp_path, monkeypatch):
    """Finding 7: the quiet file is written via tmp+rename so a reader can
    never see a truncated empty file mid-write."""
    import reachy_subconscious_expression_app.notifications as notif_mod
    from reachy_subconscious_expression_app.notifications import quiet
    p = tmp_path / "quiet-until"
    monkeypatch.setattr(notif_mod, "QUIET_FILE", p, raising=False)
    monkeypatch.setattr(quiet, "QUIET_FILE", p, raising=False)
    until = quiet.set_quiet_window(60)
    assert float(p.read_text()) == until
    assert not p.with_suffix(p.suffix + ".tmp").exists()


# ---- bounded critical re-announce (patch) --------------------------------
# Critical notifications were exempt from MAX_REANNOUNCE_COUNT and never
# age-pruned, so an unACK'd one re-fired forever and replayed on every reboot.
# They now burn in after a generous play cap OR a wall-clock TTL — still
# pending + ACKable, just no longer auto-re-firing.

def test_critical_keeps_nagging_within_budget(q):
    """Within the generous critical budget, a critical still re-announces."""
    import time
    a = q.enqueue(NotificationRequest(message="fire", urgency="critical"))
    q.mark_delivered(a.id)
    q.mark_delivered(a.id)  # a re-fire
    row = json.loads(q.path.read_text().splitlines()[0])
    assert row.get("burnedin") in (False, None)
    assert any(d.id == a.id for d in q.peek_due_for_announce())


def test_critical_burns_in_after_generous_cap(q, monkeypatch):
    """A critical stops auto-re-firing once it exhausts the play cap; it stays
    pending + unACK'd (still ACKable) and drops out of peek_due_for_announce."""
    from reachy_subconscious_expression_app.notifications import models
    monkeypatch.setattr(models, "CRITICAL_MAX_REANNOUNCE_COUNT", 3)
    monkeypatch.setattr(models, "CRITICAL_REANNOUNCE_TTL_S", 10 ** 9)
    a = q.enqueue(NotificationRequest(message="fire", urgency="critical"))
    for _ in range(3):
        q.mark_delivered(a.id)
    row = json.loads(q.path.read_text().splitlines()[0])
    assert row["announce_count"] == 3
    assert row["burnedin"] is True
    assert row["acknowledged"] is False           # still ACKable
    assert not any(d.id == a.id for d in q.peek_due_for_announce())


def test_critical_burns_in_after_ttl(q, monkeypatch):
    """A critical that has been alive past the TTL burns in even though it is
    nowhere near the play cap (the 'replays for days / on every boot' case)."""
    import time
    from reachy_subconscious_expression_app.notifications import models
    monkeypatch.setattr(models, "CRITICAL_MAX_REANNOUNCE_COUNT", 9999)
    monkeypatch.setattr(models, "CRITICAL_REANNOUNCE_TTL_S", 3600.0)
    a = q.enqueue(NotificationRequest(message="leak", urgency="critical"))
    # Age the row past the TTL (received 2h ago, TTL 1h).
    rows = [json.loads(x) for x in q.path.read_text().splitlines() if x.strip()]
    rows[0]["received_at"] = time.time() - 7200
    q.path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    q.mark_delivered(a.id)
    row = json.loads(q.path.read_text().splitlines()[0])
    assert row["burnedin"] is True
    assert row["acknowledged"] is False
    assert not any(d.id == a.id for d in q.peek_due_for_announce())


def test_high_still_burns_in_at_default_cap(q):
    """Regression: non-critical (high) is unchanged — burns in at the small
    MAX_REANNOUNCE_COUNT default (3)."""
    a = q.enqueue(NotificationRequest(message="alert", urgency="high"))
    for _ in range(3):
        q.mark_delivered(a.id)
    row = json.loads(q.path.read_text().splitlines()[0])
    assert row["burnedin"] is True

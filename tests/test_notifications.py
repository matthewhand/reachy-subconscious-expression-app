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

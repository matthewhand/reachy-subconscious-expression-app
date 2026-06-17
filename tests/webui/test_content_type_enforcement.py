"""M49.9 — Content-Type enforcement on mutating endpoints.

Strategy: option (B) from the design — form-using routes (the HTMX/Alpine
admin tabs) are exempted; everything else POST/PUT/DELETE with a body
must declare `Content-Type: application/json`. The win: cross-origin
form POSTs (which browsers don't preflight for application/x-www-form-
urlencoded) get rejected with 415, forcing the attacker to use JSON and
therefore trip the CORS preflight. That's the actual CSRF defense.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app import notifications as notif_mod
    from reachy_subconscious_expression_app.notifications import NotificationQueue
    from reachy_subconscious_expression_app.webui import server

    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", fresh_queue)
    return TestClient(server.app)


def test_notify_rejects_text_plain(client):
    r = client.post(
        "/notify",
        content='{"message": "hi"}',
        headers={"Content-Type": "text/plain"},
    )
    assert r.status_code == 415, r.text
    body = r.json()
    assert body["ok"] is False
    assert "Content-Type" in body["error"] or "content-type" in body["error"].lower()


def test_notify_rejects_form_urlencoded(client):
    """The critical CSRF test: a cross-origin form POST that sends
    application/x-www-form-urlencoded must be rejected. (The browser
    wouldn't preflight that, so without this check the attacker's tab
    could fire /notify silently.)"""
    r = client.post(
        "/notify",
        content="message=hi",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 415, r.text


def test_notify_accepts_application_json(client):
    r = client.post(
        "/notify",
        json={"message": "hi"},
    )
    assert r.status_code == 200, r.text


def test_form_exempted_route_still_accepts_form(client):
    """`/notify/ack` is exempt (uses Form(...)), so the old HTMX-style
    submission keeps working."""
    # Enqueue one critical notification, then ack it via the form route.
    posted = client.post(
        "/notify", json={"message": "fire", "urgency": "critical"}
    ).json()
    r = client.post("/notify/ack", data={"id": posted["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


def test_delete_without_body_allowed(client):
    """DELETE with no body shouldn't require a Content-Type."""
    r = client.delete("/notify/quiet")
    assert r.status_code == 200, r.text


def test_get_unaffected_by_content_type(client):
    r = client.get("/health", headers={"Content-Type": "text/plain"})
    assert r.status_code == 200

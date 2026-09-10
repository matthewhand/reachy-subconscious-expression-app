"""GET/POST /urgent_media — HA media_player picker for urgent-notify duck."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.integrations import urgent_media
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(urgent_media, "ENTITY_FILE", tmp_path / "urgent-media-player")
    monkeypatch.delenv("REACHY_URGENT_MEDIA_PLAYER", raising=False)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.integrations.ha_client.ha_url",
        lambda: "http://ha:8123",
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.integrations.ha_client.ha_token",
        lambda: "t",
    )
    monkeypatch.setattr(urgent_media, "list_ha_media_players", lambda: [
        {"entity_id": "media_player.tv", "name": "TV", "state": "playing"},
        {"entity_id": "media_player.office_speaker", "name": "Office", "state": "idle"},
    ])


def test_get_lists_players_and_default_selection(client):
    r = client.get("/urgent_media")
    assert r.status_code == 200
    body = r.json()
    assert body["ha_configured"] is True
    assert body["entity_ids"] == ["media_player.tv"]
    assert body["players"][0]["entity_id"] == "media_player.tv"


def test_post_replaces_selection(client):
    r = client.post("/urgent_media", json={
        "entity_ids": ["media_player.office_speaker"],
    })
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["entity_ids"] == ["media_player.office_speaker"]
    assert client.get("/urgent_media").json()["entity_ids"] == [
        "media_player.office_speaker"]


def test_settings_template_has_picker():
    html = (
        __import__("pathlib").Path(
            "reachy_subconscious_expression_app/webui/templates/settings.html"
        ).read_text(encoding="utf-8")
    )
    assert 'data-testid="setting-urgent-media"' in html
    assert "/urgent_media" in html

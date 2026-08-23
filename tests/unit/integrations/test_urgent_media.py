"""Pause/resume HA media_player around urgent announces."""

from __future__ import annotations

from reachy_subconscious_expression_app.integrations import urgent_media as um


def test_pause_if_playing_pauses_and_resume_replays(monkeypatch, tmp_path):
    monkeypatch.setattr(um, "ENTITY_FILE", tmp_path / "eid")
    um.set_entity_id("media_player.tv")
    monkeypatch.setenv("HA_URL", "http://ha:8123")
    monkeypatch.setenv("HA_TOKEN", "t")
    calls = []

    def ha_get(path):
        calls.append(("get", path))
        return {"ok": True, "data": {"state": "playing", "entity_id": "media_player.tv"}}

    def call_service(domain, service, data=None, **k):
        calls.append((service, data))
        return {"ok": True, "data": []}

    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_url", lambda: "http://ha:8123")
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_token", lambda: "t")
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_get", ha_get)
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.call_service", call_service)

    assert um.pause_if_playing() == ["media_player.tv"]
    um.resume_if_paused(["media_player.tv"])
    assert ("media_pause", {"entity_id": "media_player.tv"}) in calls
    assert ("media_play", {"entity_id": "media_player.tv"}) in calls


def test_idle_does_not_pause(monkeypatch, tmp_path):
    monkeypatch.setattr(um, "ENTITY_FILE", tmp_path / "eid")
    um.set_entity_id("media_player.tv")
    monkeypatch.setenv("HA_URL", "http://ha:8123")
    monkeypatch.setenv("HA_TOKEN", "t")
    calls = []
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_url", lambda: "http://ha:8123")
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_token", lambda: "t")
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.integrations.ha_client.ha_get",
        lambda path: {"ok": True, "data": {"state": "idle"}},
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.integrations.ha_client.call_service",
        lambda *a, **k: calls.append(a) or {"ok": True},
    )
    assert um.pause_if_playing() == []
    um.resume_if_paused([])
    assert calls == []


def test_entity_ids_roundtrip_and_parse(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_URGENT_MEDIA_PLAYER", raising=False)
    monkeypatch.setattr(um, "ENTITY_FILE", tmp_path / "eid")
    um.set_entity_ids(["media_player.tv", "media_player.office_speaker"])
    assert um.entity_ids() == ["media_player.tv", "media_player.office_speaker"]
    um.set_entity_ids([])
    assert um.entity_ids() == []


def test_no_ha_is_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(um, "ENTITY_FILE", tmp_path / "eid")
    um.set_entity_id("media_player.tv")
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_url", lambda: None)
    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_token", lambda: None)
    assert um.pause_if_playing() == []

"""API contract tests for /voice_profiles endpoints (issue #181)."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import voice_profile as vp
from reachy_subconscious_expression_app.webui import server


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Redirect voice profiles file and clear caches."""
    monkeypatch.setenv("REACHY_VOICE_PROFILES_FILE", str(tmp_path / "voice-profiles.json"))
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")
    vp.clear_options_cache()


@pytest.fixture
def client():
    return TestClient(server.app)


def test_get_voice_profiles_returns_resolved(client):
    """GET /voice_profiles returns resolved profiles for default/mode/wake."""
    r = client.get("/voice_profiles")
    assert r.status_code == 200
    data = r.json()

    assert "default" in data
    assert isinstance(data["default"], dict)
    assert "profile" in data["default"]
    assert "sources" in data["default"]
    assert "egress" in data["default"]
    assert "health" in data["default"]
    assert "worst_egress" in data["default"]
    assert "persona_name" in data["default"]


def test_get_voice_profiles_options_returns_selectable(client):
    """GET /voice_profiles/options returns selectable options per field."""
    r = client.get("/voice_profiles/options")
    assert r.status_code == 200
    data = r.json()

    # Router wraps in "options" key
    assert "options" in data
    opts = data["options"]

    assert "pipeline" in opts
    assert "stt" in opts
    assert "llm" in opts
    assert "llm_fallback" in opts
    assert "tts" in opts
    assert "diarizer" in opts
    assert "persona" in opts

    # Each field has options with id, label, allowed, egress, health
    for field_opts in opts.values():
        for opt in field_opts:
            assert "id" in opt
            assert "label" in opt
            assert "allowed" in opt
            assert "egress" in opt
            assert "health" in opt


def test_put_voice_profile_default_valid(client):
    """PUT /voice_profiles/default/default accepts valid profile."""
    # First get valid options
    r = client.get("/voice_profiles/options")
    assert r.status_code == 200
    opts = r.json()["options"]

    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    # Save a profile
    payload = {
        "pipeline": "local",
        "stt": "onboard_tiny",
        "tts": "piper",
        "persona": persona_id,
    }
    r = client.put("/voice_profiles/default/default", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True

    # Verify it was saved
    r = client.get("/voice_profiles")
    assert r.json()["default"]["profile"]["pipeline"] == "local"
    assert r.json()["default"]["profile"]["stt"] == "onboard_tiny"
    assert r.json()["default"]["profile"]["tts"] == "piper"
    assert r.json()["default"]["profile"]["persona"] == persona_id


def test_put_voice_profile_mode_valid(client):
    """PUT /voice_profiles/mode/{mode} accepts valid profile."""
    r = client.get("/voice_profiles/options")
    opts = r.json()["options"]
    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    # Switch to lan scope for pipecat
    os.environ["REACHY_PROCESSING_SCOPE"] = "lan"
    vp.clear_options_cache()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(vp, "_get_lan_models", lambda: {"stt": [], "llm": [], "tts": [], "diarizer": []})

    payload = {"pipeline": "pipecat", "persona": persona_id}
    r = client.put("/voice_profiles/mode/expressive_chat", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True


def test_put_voice_profile_rejects_unknown_id(client):
    """PUT rejects unknown option IDs."""
    payload = {"pipeline": "nonexistent_pipeline"}
    r = client.put("/voice_profiles/default/default", json=payload)
    assert r.status_code == 400
    assert "Unknown pipeline" in r.text


def test_put_voice_profile_scope_refusal(client):
    """PUT returns 409 for cloud choices under device scope."""
    os.environ["REACHY_PROCESSING_SCOPE"] = "device"
    vp.clear_options_cache()

    payload = {"pipeline": "pipecat"}  # disallowed under device by default
    r = client.put("/voice_profiles/default/default", json=payload)
    assert r.status_code == 409
    assert "disallowed" in r.text.lower() or "scope" in r.text.lower()


def test_put_voice_profile_wake_valid(client):
    """PUT /voice_profiles/wake/{wake} accepts valid profile."""
    r = client.get("/voice_profiles/options")
    opts = r.json()["options"]
    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    payload = {
        "pipeline": "local",
        "persona": persona_id,
    }
    r = client.put("/voice_profiles/wake/okay_nabu", json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True


def test_delete_voice_profile_default_field(client):
    """DELETE /voice_profiles/default/default?field=pipeline removes field."""
    # First save a profile
    r = client.get("/voice_profiles/options")
    opts = r.json()["options"]
    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    payload = {
        "pipeline": "local",
        "stt": "onboard_tiny",
        "persona": persona_id,
    }
    r = client.put("/voice_profiles/default/default", json=payload)
    assert r.status_code == 200

    # Verify it's saved
    r = client.get("/voice_profiles")
    assert r.json()["default"]["sources"]["pipeline"] == "saved"

    # Delete one field
    r = client.delete("/voice_profiles/default/default?field=pipeline")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    # Verify field is gone
    r = client.get("/voice_profiles")
    assert r.json()["default"]["sources"]["pipeline"] != "saved"


def test_delete_voice_profile_default_whole(client):
    """DELETE /voice_profiles/default/default removes whole profile."""
    # First save a profile
    r = client.get("/voice_profiles/options")
    opts = r.json()["options"]
    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    payload = {
        "pipeline": "local",
        "stt": "onboard_tiny",
        "persona": persona_id,
    }
    r = client.put("/voice_profiles/default/default", json=payload)
    assert r.status_code == 200

    # Delete whole profile
    r = client.delete("/voice_profiles/default/default")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    # Verify profile is gone
    r = client.get("/voice_profiles")
    assert r.json()["default"]["sources"]["pipeline"] != "saved"
    assert r.json()["default"]["sources"]["stt"] != "saved"


def test_delete_voice_profile_mode(client):
    """DELETE /voice_profiles/mode/{mode} removes mode profile."""
    # Save mode profile via module directly (avoiding router's lan requirement)
    r = client.get("/voice_profiles/options")
    opts = r.json()["options"]
    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    os.environ["REACHY_PROCESSING_SCOPE"] = "lan"
    vp.clear_options_cache()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(vp, "_get_lan_models", lambda: {"stt": [], "llm": [], "tts": [], "diarizer": []})

    vp.save_profile("mode", "expressive_chat", vp.VoiceProfile(pipeline="pipecat", persona=persona_id))

    # Delete mode profile
    r = client.delete("/voice_profiles/mode/expressive_chat")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_delete_voice_profile_wake(client):
    """DELETE /voice_profiles/wake/{wake} removes wake profile."""
    # Save wake profile
    r = client.get("/voice_profiles/options")
    opts = r.json()["options"]
    persona_id = opts["persona"][0]["id"] if opts["persona"] else "default"

    payload = {
        "pipeline": "local",
        "persona": persona_id,
    }
    r = client.put("/voice_profiles/wake/okay_nabu", json=payload)
    assert r.status_code == 200

    # Delete wake profile
    r = client.delete("/voice_profiles/wake/okay_nabu")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_delete_voice_profile_not_found(client):
    """DELETE returns 200 but ok=False for non-existent profile."""
    r = client.delete("/voice_profiles/default/nonexistent")
    assert r.status_code == 200
    assert r.json()["ok"] is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
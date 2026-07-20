"""Settings Animation audio page + filter API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.expression import animation_audio as aa
from reachy_subconscious_expression_app.expression.primitives import (
    Primitive,
    PrimitiveRegistry,
)
import reachy_subconscious_expression_app.webui.server as server


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    aa.invalidate_sound_cache()
    dances = {"yeah_nod": Primitive("dance", "yeah_nod", "nod", 1.0)}
    emotions = {
        "laughing1": Primitive("emotion", "laughing1", "laugh", 1.0),
        "waiting": Primitive("emotion", "waiting", "wait", 1.0),
    }
    reg = PrimitiveRegistry(dances=dances, emotions=emotions)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.expression.primitives.default_registry",
        lambda: reg,
    )
    monkeypatch.setattr(aa, "detect_has_sound",
                        lambda name, kind=None: name == "laughing1")
    aa.invalidate_sound_cache()
    return TestClient(server.app)


def test_animation_audio_page_has_groupings_and_toggles(client):
    r = client.get("/animation_audio")
    assert r.status_code == 200
    html = r.text
    assert 'data-testid="animation-audio-title"' in html
    assert 'data-testid="animation-audio-master"' in html
    assert 'data-testid="animation-sound-master"' in html
    assert 'data-testid="animation-sound-master-off"' in html
    assert 'data-testid="animation-sound-master-on"' in html
    assert 'data-testid="animation-audio-with-sound"' in html
    assert 'data-testid="animation-audio-silent"' in html
    assert 'data-testid="sound-toggle"' in html
    assert 'data-testid="pick-filter-silent"' in html
    assert "With sound" in html
    assert "Silent" in html
    assert "Sidecar sound effects" in html
    assert 'type="radio"' in html
    assert "off by default" in html


def test_nav_includes_animation_audio():
    from reachy_subconscious_expression_app.webui import server as srv
    flat = [slug for _, items in srv.SETTINGS_NAV for slug, _ in items]
    assert "animation_audio" in flat
    labels = [label for _, items in srv.SETTINGS_NAV for _, label in items]
    assert "Animation audio" in labels


def test_catalog_api_and_toggle(client):
    r = client.get("/primitives/animation_audio")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["counts"]["with_sound"] >= 1
    assert body["counts"]["silent"] >= 1
    names_ws = {e["name"] for e in body["with_sound"]}
    names_si = {e["name"] for e in body["silent"]}
    assert "laughing1" in names_ws
    assert "waiting" in names_si or "yeah_nod" in names_si

    # Master defaults OFF — enable before testing per-move mute.
    client.put("/primitives/animation_audio", json={"enabled": True})
    r2 = client.put("/primitives/animation_audio",
                    json={"name": "laughing1", "sound_allowed": False})
    assert r2.status_code == 200
    assert r2.json()["ok"] is True
    assert aa.play_sound_for("laughing1") is False

    # silent filter on /primitives excludes enabled with-sound; includes muted
    r3 = client.get("/primitives?audio=silent")
    assert r3.status_code == 200
    j = r3.json()
    emo_names = {e["name"] for e in j["emotions"]}
    dance_names = {e["name"] for e in j["dances"]}
    # laughing1 muted → silent-when-played → may appear
    assert "laughing1" in emo_names
    # yeah_nod always silent
    assert "yeah_nod" in dance_names


def test_primitives_audio_sound_filter_excludes_muted(client):
    client.put("/primitives/animation_audio", json={"enabled": True})
    client.put("/primitives/animation_audio",
               json={"name": "laughing1", "sound_allowed": False})
    r = client.get("/primitives?audio=sound")
    j = r.json()
    emo_names = {e["name"] for e in j["emotions"]}
    assert "laughing1" not in emo_names


def test_master_gate_api(client):
    r = client.get("/primitives/animation_audio")
    # Ships muted
    assert r.json()["enabled"] is False
    assert aa.play_sound_for("laughing1") is False

    r2 = client.put("/primitives/animation_audio", json={"enabled": True})
    assert r2.status_code == 200
    body = r2.json()
    assert body["ok"] is True
    assert body["enabled"] is True
    assert aa.sound_enabled() is True
    assert aa.play_sound_for("laughing1") is True

    r3 = client.put("/primitives/animation_audio", json={"enabled": False})
    assert r3.json()["enabled"] is False
    assert aa.play_sound_for("laughing1") is False

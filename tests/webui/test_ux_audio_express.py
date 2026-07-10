"""UX improve: dual-audio chrome/status + Express live catalog markers."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.expression import animation_audio as aa
from reachy_subconscious_expression_app.expression.primitives import (
    Primitive,
    PrimitiveRegistry,
)
from reachy_subconscious_expression_app.tts import gate as tts_gate
import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.webui.routers import express_page


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    aa.invalidate_sound_cache()
    dances = {
        "yeah_nod": Primitive("dance", "yeah_nod", "nod", 1.0),
        "simple_nod": Primitive("dance", "simple_nod", "nod2", 1.0),
    }
    emotions = {
        "laughing1": Primitive("emotion", "laughing1", "laugh", 1.0),
        "waiting": Primitive("emotion", "waiting", "wait", 1.0),
        "thoughtful1": Primitive("emotion", "thoughtful1", "think", 1.0),
    }
    reg = PrimitiveRegistry(dances=dances, emotions=emotions)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.expression.primitives.default_registry",
        lambda: reg,
    )
    monkeypatch.setattr(
        aa, "detect_has_sound",
        lambda name, kind=None: name in ("laughing1", "thoughtful1"),
    )
    aa.invalidate_sound_cache()
    return TestClient(server.app)


def test_state_exposes_audio_status(client):
    r = client.get("/state")
    assert r.status_code == 200
    body = r.json()
    assert "audio" in body
    audio = body["audio"]
    assert audio is not None
    assert "announce_tts_enabled" in audio
    assert "animation_pick_filter" in audio
    assert audio["animation_pick_filter"] in ("all", "silent", "sound")
    assert "announce_tts_label" in audio
    assert "animation_pick_label" in audio
    assert "layers" in audio
    assert "conversation" in audio["layers"]
    assert audio["announce_tts_label"].startswith("announce:")
    assert audio["animation_pick_label"].startswith("sfx:")


def test_base_chrome_has_audio_chip_markers(client):
    html = client.get("/overview").text
    assert 'data-testid="chip-announce-tts"' in html
    assert 'data-testid="chip-anim-filter"' in html
    assert 'data-testid="overview-audio-status"' in html
    # Chip deep links (always in base chrome)
    assert 'data-testid="chip-announce-tts"' in html and 'href="/voice"' in html
    assert 'data-testid="chip-anim-filter"' in html and 'href="/animation_audio"' in html


def test_overview_audio_block_has_deeplinks(client):
    """Overview sound-at-a-glance strip: three layers + deep links."""
    html = client.get("/overview").text
    assert 'data-testid="overview-audio-status"' in html
    assert 'data-testid="overview-sound-chat"' in html
    assert 'data-testid="overview-sound-announce"' in html
    assert 'data-testid="overview-sound-sfx"' in html
    assert 'data-testid="overview-tts-label"' in html
    assert 'data-testid="overview-anim-filter-label"' in html
    assert 'data-testid="overview-link-animation-audio"' in html
    assert 'data-testid="overview-link-voice"' in html
    assert 'data-testid="overview-audio-pending"' in html
    assert 'href="/animation_audio"' in html
    assert 'href="/voice"' in html
    assert "Sound layers" in html


def test_express_lists_live_catalog_not_hardcoded_only(client):
    html = client.get("/express").text
    assert 'data-testid="express-catalog"' in html
    assert 'data-testid="express-empty"' in html
    assert 'data-testid="express-fire-btn"' in html
    # Server-baked catalog entries appear as data-name (live names, not only thoughtful1)
    assert "laughing1" in html or "yeah_nod" in html
    assert "has_sound" in html or "plays_sound" in html or "♪" in html
    # Sound-at-a-glance deep links: animation audio + voice + settings
    assert 'data-testid="express-deeplinks"' in html
    assert 'href="/settings"' in html
    assert 'href="/animation_audio"' in html
    assert 'href="/voice"' in html
    assert 'data-testid="express-link-animation-audio"' in html
    assert 'data-testid="express-link-voice"' in html
    assert "SFX filter" in html or "sfx" in html.lower()


def test_express_catalog_snapshot_honours_silent_filter(client, monkeypatch):
    aa.set_pick_filter("silent")
    snap = express_page.catalog_snapshot()
    assert snap["audio_pick_filter"] == "silent"
    assert snap["degraded"] is False
    # With-sound enabled emotions excluded when pick_filter=silent
    emo_names = {e["name"] for e in snap["emotions"]}
    assert "waiting" in emo_names  # silent emotion
    assert "laughing1" not in emo_names  # has sound + allowed
    assert all(not e["plays_sound"] for e in snap["emotions"] + snap["dances"])
    assert snap["counts"]["library_total"] >= snap["counts"]["total"]


def test_express_degraded_when_catalog_empty(monkeypatch):
    empty = PrimitiveRegistry(dances={}, emotions={})
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.expression.primitives.default_registry",
        lambda: empty,
    )
    snap = express_page.catalog_snapshot()
    assert snap["degraded"] is True
    assert snap["counts"]["total"] == 0
    assert snap["counts"]["library_total"] == 0
    client = TestClient(server.app)
    html = client.get("/express").text
    assert 'data-testid="express-empty"' in html
    assert "degraded" in html.lower() or "empty" in html.lower()
    # Empty state still deep-links to both audio settings surfaces
    assert 'data-testid="express-empty-link-animation-audio"' in html
    assert 'data-testid="express-empty-link-voice"' in html
    assert 'href="/animation_audio"' in html
    assert 'href="/voice"' in html


def test_express_not_degraded_when_pick_filter_empties_list(client, monkeypatch):
    """Pick filter that excludes everything is filter-empty, not library-degraded."""
    # Only silent primitives; force sound filter → listed total 0, library > 0
    monkeypatch.setattr(
        aa, "detect_has_sound",
        lambda name, kind=None: False,
    )
    aa.invalidate_sound_cache()
    aa.set_pick_filter("sound")
    snap = express_page.catalog_snapshot()
    assert snap["degraded"] is False
    assert snap["counts"]["library_total"] > 0
    assert snap["counts"]["total"] == 0
    html = client.get("/express").text
    # Not the library-failed banner wiring alone; pick-filter empty marker present
    assert 'data-testid="express-pick-filter-empty"' in html
    assert 'data-testid="express-filter-empty"' in html


def test_express_fire_uses_real_route(client, tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core import queue as queue_mod
    import json

    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    r = client.post("/express/emotion/laughing1", json={"prosody": "calm", "intensity": 0.5})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["primitives"] == ["laughing1"]
    lines = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
    assert lines[0]["primitives"] == ["laughing1"]

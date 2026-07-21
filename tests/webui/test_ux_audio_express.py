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
    # Dual-audio honesty: cold master-off ≠ mute-all latch
    assert "speakers_muted" in audio
    assert "pre_silent_volume" in audio
    assert audio["speakers_muted"] is False
    assert audio["pre_silent_volume"] is None


def test_base_chrome_has_audio_topbar_controls(client):
    """Announce + SFX live as topbar toggles (not overview strip chips)."""
    html = client.get("/glance").text
    assert 'data-testid="topbar-announce-toggle"' in html
    assert 'data-testid="topbar-sfx-toggle"' in html
    assert 'data-testid="topbar-sfx-menu"' in html
    assert 'data-testid="topbar-sfx-off"' in html
    assert 'data-testid="topbar-sfx-silent"' in html
    assert 'data-testid="topbar-sfx-sound"' in html
    assert 'data-testid="topbar-sfx-settings"' in html
    assert 'data-testid="topbar-audio-msg"' in html
    assert 'data-testid="topbar-ws-status"' in html
    assert 'aria-pressed' in html
    assert 'aria-haspopup="menu"' in html
    assert 'href="/animation_audio"' in html
    # Honesty: menu Mute all = speakers vol 0% (not one-tap cycle)
    assert "Mute all speakers (vol 0%)" in html or "Mute all (vol 0%)" in html
    assert "E-stop requested" in html
    assert "cycleSfx" in html
    assert "order = ['silent', 'sound']" in html or "Never one-tap into mute-all" in html
    assert "mute_all" in html  # distinct SFX mode from cold master-off
    assert 'data-testid="topbar-estop-pending"' in html
    assert "window.reachyFetch" in html or "window.reachyUrl" in html
    assert 'data-testid="topbar-hotkey-legend"' in html
    assert 'data-testid="mode-consequence"' in html
    assert 'data-testid="topbar-quiet-enable"' in html
    assert "hangBusy" in html
    # Notif modal must cloak to avoid full-screen FOUC
    assert 'x-show="showNotifModal" x-cloak' in html
    # Legacy overview sound strip + status chips removed
    assert 'data-testid="overview-audio-status"' not in html
    assert 'data-testid="chip-announce-tts"' not in html
    assert 'data-testid="chip-anim-filter"' not in html


def test_topbar_audio_controls_on_every_page(client):
    """Topbar dual-audio controls are base chrome on every page."""
    for path in ("/glance", "/signals", "/settings", "/voice"):
        html = client.get(path).text
        assert 'data-testid="topbar-announce-toggle"' in html, path
        assert 'data-testid="topbar-sfx-toggle"' in html, path


def test_express_lists_live_catalog_not_hardcoded_only(client):
    html = client.get("/glance?mode=puppet").text
    assert 'data-testid="express-catalog"' in html
    assert 'data-testid="express-empty"' in html
    assert 'data-testid="express-fire-btn"' in html
    assert "plays_sound" in html
    assert 'href="/animation_audio"' in html
    assert "sfx" in html.lower()


def test_express_catalog_snapshot_honours_silent_filter(client, monkeypatch):
    aa.set_sound_enabled(True)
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


def test_express_plays_sound_false_when_master_off(client):
    """♪ / plays_sound must respect master SFX gate (glyph honesty)."""
    assert aa.sound_enabled() is False  # default cold off
    snap = express_page.catalog_snapshot()
    with_asset = [e for e in snap["emotions"] + snap["dances"] if e["has_sound"]]
    assert with_asset, "fixture catalog should include has_sound entries"
    assert all(e["plays_sound"] is False for e in with_asset)


def test_mute_all_put_exposes_speakers_muted_on_state(client, monkeypatch, tmp_path):
    """Master off with volume latch → /state.audio.speakers_muted."""
    class _Vol:
        def __init__(self):
            self.pct = 70
        def get_volume(self):
            return self.pct
        def set_volume(self, p):
            self.pct = int(p)
            return True
    vol = _Vol()
    # Enable then mute so pre_silent_volume latches (value may come from ctl)
    aa.set_sound_enabled(True, volume_ctl=vol)
    info = aa.set_sound_enabled(False, volume_ctl=vol)
    assert aa.pre_silent_volume() is not None
    assert info.get("pre_silent_volume") is not None or aa.pre_silent_volume() is not None
    r = client.get("/state")
    assert r.status_code == 200
    audio = r.json()["audio"]
    assert audio["animation_sound_enabled"] is False
    assert audio["speakers_muted"] is True
    assert audio["animation_pick_label"] == "sfx: mute all (vol 0%)"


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
    html = client.get("/glance?mode=puppet").text
    assert 'data-testid="express-empty"' in html
    assert "degraded" in html.lower()
    assert 'href="/animation_audio"' in html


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
    html = client.get("/glance?mode=puppet").text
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

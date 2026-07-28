"""Topbar speaker volume — GET/POST /audio/volume + chrome markers.

ALSA is mocked so hermetic CI never shells out to amixer.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.expression import animation_audio as aa
from reachy_subconscious_expression_app.webui import server


class _FakeVol:
    def __init__(self, pct: int = 70):
        self.control = "PCM"
        self._pct = int(pct)
        self.sets: list[int] = []

    def current_percent(self):
        return self._pct

    def set_percent(self, p: int) -> bool:
        self._pct = max(0, min(100, int(p)))
        self.sets.append(self._pct)
        return True


@pytest.fixture
def client(tmp_path, monkeypatch):
    pol = tmp_path / "anim-audio.json"
    monkeypatch.setattr(aa, "POLICY_FILE", pol)
    aa.invalidate_policy_cache()
    # default master on, no latch
    aa._write_policy({
        "enabled": True,
        "pick_filter": "all",
        "pre_silent_volume": None,
        "disabled_sound": [],
    })
    fake = _FakeVol(65)
    monkeypatch.setattr(aa, "_default_volume_controller", lambda: fake)
    return TestClient(server.app), fake


def test_get_audio_volume_returns_pct(client):
    c, fake = client
    r = c.get("/audio/volume")
    assert r.status_code == 200
    body = r.json()
    assert body["volume_pct"] == 65
    assert body["speakers_muted"] is False
    assert body["animation_sound_enabled"] is True
    assert body.get("control") == "PCM"


def test_post_audio_volume_sets_alsa(client):
    c, fake = client
    r = c.post("/audio/volume", json={"volume_pct": 40})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["volume_pct"] == 40
    assert fake.sets[-1] == 40
    assert c.get("/audio/volume").json()["volume_pct"] == 40


def test_post_audio_volume_rejects_out_of_range(client):
    c, _fake = client
    r = c.post("/audio/volume", json={"volume_pct": 150})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_post_volume_while_mute_all_unmutes_and_applies_level(client, tmp_path, monkeypatch):
    c, fake = client
    # Latch mute-all (master off + pre_silent)
    aa.invalidate_policy_cache()
    aa._write_policy({
        "enabled": False,
        "pick_filter": "all",
        "pre_silent_volume": 80,
        "disabled_sound": [],
    })
    fake._pct = 0
    r = c.post("/audio/volume", json={"volume_pct": 55})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["unmuted_from_mute_all"] is True
    assert body["speakers_muted"] is False
    assert body["animation_sound_enabled"] is True
    assert body["volume_pct"] == 55
    assert fake.sets[-1] == 55
    aa.invalidate_policy_cache()
    pol = aa._read_policy()
    assert pol["enabled"] is True
    assert pol.get("pre_silent_volume") is None


def test_post_volume_zero_does_not_create_mute_all_latch(client):
    c, fake = client
    r = c.post("/audio/volume", json={"volume_pct": 0})
    assert r.status_code == 200
    assert r.json()["volume_pct"] == 0
    pol = aa._read_policy()
    assert pol["enabled"] is True  # still master on
    assert pol.get("pre_silent_volume") is None
    assert fake.sets[-1] == 0


def test_topbar_includes_volume_control(client):
    c, _fake = client
    html = c.get("/glance").text
    assert 'data-testid="topbar-volume"' in html
    assert 'data-testid="topbar-volume-slider"' in html
    assert 'data-testid="topbar-volume-label"' in html
    assert "/audio/volume" in html or "setVolume" in html

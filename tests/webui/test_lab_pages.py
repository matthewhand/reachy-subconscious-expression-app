"""GET /lab* — experimental prototype pages render with lab chrome."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


PAGES = ["", "/deck", "/rhythm", "/moodpad", "/copilot"]


@pytest.mark.parametrize("suffix", PAGES)
def test_lab_page_renders(client, suffix):
    r = client.get(f"/lab{suffix}")
    assert r.status_code == 200
    assert 'data-testid="lab-chrome"' in r.text
    assert "experimental" in r.text.lower()


def test_lab_index_links_all_concepts(client):
    html = client.get("/lab").text
    for slug in ("deck", "rhythm", "moodpad", "copilot"):
        assert f'href="/lab/{slug}"' in html
        assert f'data-testid="lab-card-{slug}"' in html


def test_rhythm_wires_live_night_volume(client):
    html = client.get("/lab/rhythm").text
    assert 'data-testid="lab-rhythm-apply"' in html
    assert "Apply to robot" in html
    assert "labFetch('/night_volume'" in html
    assert 'method: \'POST\'' in html or "method: \"POST\"" in html
    assert "synced · live" in html
    assert 'data-testid="lab-rhythm-sync"' in html
    assert "sandbox" in html
    assert "seedSleepFromLive" in html or "windowToSleep" in html
    assert "Quiet and guard" in html and "proposed" in html


def test_rhythm_graduated_banner_links_schedule(client):
    html = client.get("/lab/rhythm").text
    assert 'data-testid="lab-rhythm-graduated"' in html
    assert 'href="/schedule"' in html
    assert "graduated" in html.lower()
    assert 'data-testid="lab-rhythm-timeline"' in html
    assert 'data-testid="lab-rhythm-apply"' in html


def test_moodpad_wires_live_express_fire(client):
    html = client.get("/lab/moodpad").text
    assert 'data-testid="lab-moodpad-pad"' in html
    assert 'data-testid="lab-moodpad-dot"' in html
    assert 'data-testid="lab-moodpad-readout"' in html
    assert 'data-testid="lab-moodpad-primitives"' in html
    assert 'data-testid="lab-moodpad-avatar"' in html
    assert 'data-testid="lab-moodpad-live"' in html
    assert 'data-testid="lab-moodpad-play-robot"' in html
    assert "Play on robot" in html
    assert 'data-testid="lab-moodpad-live-status"' in html
    assert "labFetch('/primitives'" in html
    assert "/primitives/by_mood/" in html
    assert "/express/" in html
    assert "Play on robot enqueues a real primitive (FAMILY)" in html


def test_copilot_wires_live_family_endpoints(client):
    html = client.get("/lab/copilot").text
    assert 'data-testid="lab-copilot-log"' in html
    assert 'data-testid="lab-copilot-input"' in html
    assert 'data-testid="lab-copilot-send"' in html
    assert 'data-testid="lab-copilot-drawer"' in html
    assert 'data-testid="lab-copilot-export-json"' in html
    assert 'data-testid="lab-copilot-reset-demo"' in html
    assert 'data-testid="lab-copilot-live"' in html
    assert "window.labFetch" in html
    assert "jget('/night_volume')" in html or "labFetch('/night_volume'" in html
    assert "jpost('/night_volume'" in html or "labFetch('/night_volume'" in html
    assert "jget('/autosleep')" in html or "labFetch('/autosleep'" in html
    assert "jpost('/autosleep'" in html or "labFetch('/autosleep'" in html
    assert "jget('/audio/normalize')" in html or "labFetch('/audio/normalize'" in html
    assert "jpost('/audio/normalize'" in html or "labFetch('/audio/normalize'" in html
    assert "jget('/wake_words/armed')" in html or "labFetch('/wake_words/armed'" in html
    assert "jpost('/wake_words/armed'" in html or "labFetch('/wake_words/armed'" in html
    assert "jget('/boot_mode')" in html or "labFetch('/boot_mode'" in html
    assert "jpost('/boot_mode'" in html or "labFetch('/boot_mode'" in html
    assert "jget('/urgent_media')" in html or "labFetch('/urgent_media'" in html
    assert "Apply writes matching FAMILY endpoints" in html
    assert "method: 'POST'" in html or 'method: "POST"' in html
    assert "hydrateLive" in html
    assert "writeLive" in html
    assert "'live'" in html and "'sim'" in html


def test_lab_shell_exposes_token_aware_fetch(client):
    html = client.get("/lab").text
    assert "window.labFetch" in html
    assert "searchParams.set('token', t)" in html


def test_lab_pages_absent_from_prod_nav():
    prod = TestClient(server.app).get("/voice").text
    assert "/lab/" not in prod


def test_lab_shell_uses_hud_chrome(client):
    html = client.get("/lab").text
    assert 'data-testid="lab-chrome"' in html
    assert "hud-bar" in html
    assert "hud-island--id" in html
    assert "hud-island--sound" in html
    assert "hud-island--safety" in html
    assert 'data-testid="lab-tile-glance"' in html
    assert 'data-testid="lab-tile-guard"' in html
    assert 'data-testid="lab-tile-puppet"' in html
    assert 'data-testid="lab-tile-watch"' in html
    assert "E-STOP" in html
    assert "experimental" in html.lower()


def test_deck_wires_live_family_controls(client):
    html = client.get("/lab/deck").text
    assert 'data-testid="lab-deck-live"' in html
    assert 'data-testid="lab-deck-estop"' in html
    assert 'data-testid="lab-deck-mode-sleep"' in html
    assert 'data-testid="lab-deck-mode-active"' in html
    assert 'data-testid="lab-deck-mode-animated"' in html
    assert 'data-testid="lab-deck-mode-guard"' in html
    assert 'data-testid="lab-deck-mode-puppet"' in html
    assert ">Statue<" in html
    assert ">Animated<" in html
    assert 'href="/glance?mode=puppet"' in html
    assert "hit FAMILY endpoints" in html
    assert "/control/terminate_motors" in html
    assert "/control/reset_head" in html
    assert "/control/conversation" in html
    assert "/audio/volume" in html
    assert "/wake_words/armed" in html
    assert "/guard/enter" in html
    assert "/guard/exit" in html
    assert "reason=lab-deck" in html or "'lab-deck'" in html or '"lab-deck"' in html
    assert "pad_view" in html
    assert "labFetch" in html
    assert "Promise.all" in html
    assert "Disable motors now" in html
    assert "Put the live robot to Sleep" in html
    assert "mixed live / sim" in TestClient(server.app).get("/lab").text
    assert "simulated data" not in TestClient(server.app).get("/lab").text.lower() or "mixed live" in TestClient(server.app).get("/lab").text

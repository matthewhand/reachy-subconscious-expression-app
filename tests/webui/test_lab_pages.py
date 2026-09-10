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

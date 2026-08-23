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


def test_lab_pages_absent_from_prod_nav():
    prod = TestClient(server.app).get("/voice").text
    assert "/lab/" not in prod

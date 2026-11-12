"""Lab catalog + Rhythm graduation to /schedule."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import demo, server
from reachy_subconscious_expression_app.webui.routers import lab as lab_router


def test_experiments_catalog_has_four_and_rhythm_graduated():
    slugs = [e["slug"] for e in lab_router.EXPERIMENTS]
    assert slugs == ["deck", "rhythm", "moodpad", "copilot"]
    rhythm = next(e for e in lab_router.EXPERIMENTS if e["slug"] == "rhythm")
    assert rhythm["status"] == "graduated"
    assert rhythm["core_route"] == "/schedule"


def test_lab_index_renders_catalog_and_howto():
    html = TestClient(server.app).get("/lab").text
    assert 'data-testid="lab-promote-howto"' in html
    assert 'data-testid="lab-core-schedule"' in html
    assert 'href="/schedule"' in html
    for slug in ("deck", "rhythm", "moodpad", "copilot"):
        assert f'data-testid="lab-card-{slug}"' in html
        assert f'data-testid="lab-status-{slug}"' in html
        assert f'href="/lab/{slug}"' in html


def test_lab_docs_exist():
    p = Path("docs/LAB.md")
    assert p.is_file()
    body = p.read_text(encoding="utf-8")
    assert "Graduation checklist" in body
    assert "/schedule" in body
    assert "Rhythm" in body


def test_hosted_demo_keeps_all_lab_cards():
    html = TestClient(demo.create_app()).get("/lab").text
    assert 'data-testid="demo-banner"' in html
    for slug in ("deck", "rhythm", "moodpad", "copilot"):
        assert f'data-testid="lab-card-{slug}"' in html

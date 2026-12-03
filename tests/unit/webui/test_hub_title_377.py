"""#377 — /settings H2 reflects the multi-domain hub, not Behaviour-only."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_hub_title_not_behaviour_only():
    html = SETTINGS.read_text()
    assert "Settings — Core" in html
    assert "Settings — Behaviour" not in html
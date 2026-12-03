"""#395 — 'NIGHT — pending' badge is visually distinct from dimmed."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)
STYLE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "style.css"
)


def test_pending_badge_class():
    html = SETTINGS.read_text()
    assert "badge--pending" in html
    css = STYLE.read_text()
    assert ".badge.badge--pending" in css
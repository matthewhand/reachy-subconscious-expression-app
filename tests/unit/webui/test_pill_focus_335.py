"""#335 — ambient pills have a visible focus ring."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STYLE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "style.css"
)


def test_ambient_pill_focus_visible():
    css = STYLE.read_text()
    assert ".ambient-pill:focus-visible" in css
    assert "outline" in css
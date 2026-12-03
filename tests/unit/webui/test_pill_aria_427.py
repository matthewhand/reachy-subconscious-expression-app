"""#427 — active ambient pill sets aria-pressed."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_pill_aria_pressed():
    src = JS.read_text()
    block = src.split("function renderPills", 1)[1].split("return wrap;", 1)[0]
    assert "aria-pressed" in block
    assert "active ? 'true' : 'false'" in block
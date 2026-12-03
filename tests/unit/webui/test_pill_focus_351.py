"""#351 — window pill bar preserves focus after a pick."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_pill_bar_restores_focus():
    src = JS.read_text()
    assert "hadFocus" in src
    assert "aria-pressed=\"true\"" in src
    assert ".focus()" in src
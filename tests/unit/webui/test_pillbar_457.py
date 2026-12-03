"""#457 — ambient renderPillsBar rebuilds the pill bar."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_pillbar_rebuilds():
    src = JS.read_text()
    block = src.split("function renderPillsBar", 1)[1].split("function ", 1)[0]
    assert "pillsSlot.innerHTML = ''" in block
    assert "renderPills(" in block
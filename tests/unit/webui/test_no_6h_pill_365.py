"""#365 — no invalid 6h ambient history pill (max 5h)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_no_6h_pill():
    src = JS.read_text()
    block = src.split("const WINDOW_PILLS", 1)[1].split("];", 1)[0]
    assert "6 h" not in block
    assert "5 h max" in block
    assert "18000" in block
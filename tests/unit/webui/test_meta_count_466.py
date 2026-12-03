"""#466 — ambient renderMeta shows count and refreshed time."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_meta_count_and_refreshed():
    src = JS.read_text()
    block = src.split("function renderMeta", 1)[1].split("return div;", 1)[0]
    assert "samples: <strong>${data.count}</strong>" in block
    assert "refreshed ${fmtTime(data.ts_now)}" in block
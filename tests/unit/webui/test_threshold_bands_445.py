"""#445 — ambient chart renders 5 threshold bands."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_five_threshold_bands():
    src = JS.read_text()
    block = src.split("const bands = [", 1)[1].split("];", 1)[0]
    # 5 band entries
    assert block.count("[") == 5
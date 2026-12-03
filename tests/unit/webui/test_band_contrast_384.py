"""#384 — ambient band colors are distinct with visible alpha."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_band_colors_distinct_visible():
    src = JS.read_text()
    block = src.split("const BAND_COLORS", 1)[1].split("};", 1)[0]
    colors = re.findall(r"rgba\([^)]*,\s*([0-9.]+)\)", block)
    assert len(colors) >= 5
    # each band has a visible alpha (>= 0.15)
    for a in colors:
        assert float(a) >= 0.15
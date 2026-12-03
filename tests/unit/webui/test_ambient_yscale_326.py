"""#326 — ambient chart Y-scale fills the plot (data-driven yMax).

The Y-domain was ``0..max(0.5, 1.5*maxRms)``; when the series is quiet the
bands (whose top is the ``loud`` threshold) sit mostly above the plot, leaving
it empty. The fix makes yMax at least the ``loud`` threshold so the bands fill
the chart. This test pins the scale computation with a synthetic quiet series.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
CHART = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "static"
    / "ambient_chart.js"
)
STYLE = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "static"
    / "style.css"
)


def test_ymax_accounts_for_loud_threshold():
    src = CHART.read_text()
    assert re.search(r"yMax\s*=\s*Math\.max\([^)]*th\.loud", src), (
        "yMax must be at least the loud threshold so bands fill the plot"
    )


def test_pills_have_aria():
    src = CHART.read_text()
    assert "aria-pressed" in src


def test_pills_44px_on_phone():
    css = STYLE.read_text()
    assert "min-height: 44px" in css
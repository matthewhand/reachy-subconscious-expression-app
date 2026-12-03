"""#435 — MAX_SINCE_S equals the 5h pill (18000)."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_max_since_matches_5h_pill():
    src = JS.read_text()
    m = re.search(r"MAX_SINCE_S\s*=\s*(\d+)", src)
    assert m and int(m.group(1)) == 18000
    assert "{ label: '5 h max', s: 18000 }" in src
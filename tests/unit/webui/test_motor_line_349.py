"""#349 — Signals motor line uses operator language + live-refreshes."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "templates"
    / "signals.html"
)


def test_motor_line_no_raw_none_and_live_refresh():
    html = SIGNALS.read_text()
    # never renders a raw Python None
    assert "or 'n/a'" not in html
    # operator-language mapper + the existing 3s live poll remain
    assert "motorLabel" in html
    assert "setInterval(load,3000)" in html
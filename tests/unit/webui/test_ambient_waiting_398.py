"""#398 — ambient 'Room audio waiting' only when no data."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "signals.html"
)


def test_ambient_waiting_gated():
    html = SIGNALS.read_text()
    assert 'x-show="!amb"' in html
    assert "Room audio waiting" in html
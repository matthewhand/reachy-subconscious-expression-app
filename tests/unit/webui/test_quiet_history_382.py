"""#382 — auto-quiet history empty-state is operator language."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "signals.html"
)


def test_auto_quiet_empty_state():
    html = SIGNALS.read_text()
    assert "No auto-quiet events yet." in html
    assert "None" not in html.split("signals-auto-quiet", 1)[1].split("</div>", 1)[0]
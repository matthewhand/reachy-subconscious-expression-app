"""#392 — motor primitive label is operator language (capitalized)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SIGNALS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "signals.html"
)


def test_motor_label_operator_language():
    html = SIGNALS.read_text()
    assert "charAt(0).toUpperCase()" in html
    assert "replace(/[_-]+/g, ' ')" in html
    # no raw lowercase idle fallback
    assert "or 'idle'" not in html
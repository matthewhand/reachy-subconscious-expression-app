"""#446 — quiet-mode enable/disable controls present."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_quiet_controls_present():
    html = SETTINGS.read_text()
    assert 'data-testid="quiet-enable"' in html
    assert 'data-testid="quiet-disable"' in html
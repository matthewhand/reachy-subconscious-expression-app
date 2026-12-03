"""#399 — quiet-mode status badge class reflects on/off."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_quiet_badge_class():
    html = SETTINGS.read_text()
    assert "quietClass(a) { return a ? 'badge badge--state badge--error' : 'badge badge--state badge--off'; }" in html
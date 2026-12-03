"""#362 — night badge says 'dimmed' only when applied_phase is night."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_night_badge_applied_phase_guard():
    html = SETTINGS.read_text()
    assert "applied_phase === 'night' ? 'NIGHT — dimmed'" in html
    assert "NIGHT — pending" in html
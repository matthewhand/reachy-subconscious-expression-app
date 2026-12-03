"""#385 — night-volume restore line only when applied_phase is night."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_restore_line_gated():
    html = SETTINGS.read_text()
    assert 'x-show="applied_phase === \'night\' && pre_night != null"' in html
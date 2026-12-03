"""#465 — settings phaseLabel states."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_phase_label_states():
    html = SETTINGS.read_text()
    block = html.split("phaseLabel() {", 1)[1].split("},", 1)[0]
    assert "'NIGHT — dimmed'" in block
    assert "'NIGHT — pending'" in block
    assert "return 'Day';" in block
    assert "return 'Disabled';" in block
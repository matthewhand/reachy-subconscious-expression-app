"""#455 — settings phaseClass day/night/disabled mapping."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SETTINGS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "templates" / "settings.html"
)


def test_phase_class_mapping():
    html = SETTINGS.read_text()
    block = html.split("phaseClass(p) {", 1)[1].split("},", 1)[0]
    assert "day:'badge badge--state badge--active'" in block
    assert "night:'badge badge--state badge--idle'" in block
    assert "disabled:'badge badge--state badge--off'" in block
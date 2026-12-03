"""#453 — glance activeStateLabel mapping."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_state_label_mapping():
    src = JS.read_text()
    block = src.split("activeStateLabel() {", 1)[1].split("},", 1)[0]
    assert "return 'guard'" in block
    assert "s === 'idle'" in block and "return 'awake'" in block
    assert "s === 'sleeping'" in block
    assert "s === 'listening'" in block
    assert "s === 'speaking'" in block
"""#463 — glance activeLiveEmptyVisible states."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_empty_visible_states():
    src = JS.read_text()
    block = src.split("activeLiveEmptyVisible() {", 1)[1].split("},", 1)[0]
    assert "if (this.chatLive()) return false;" in block
    assert "s === 'unknown'" in block and "return true;" in block
    assert "this.liveMode === 'active'" in block
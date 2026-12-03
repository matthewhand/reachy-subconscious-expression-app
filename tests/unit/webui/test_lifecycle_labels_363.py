"""#363 — glance lifecycle labels are consistent across idle/awake/unknown."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_lifecycle_mapping_consistent():
    src = JS.read_text()
    block = src.split("activeHint() {", 1)[1].split("},", 1)[0]
    # unknown/offline short-circuits first
    assert "unknown/offline" in block
    # idle and active share one line
    assert "GLANCE_ACTIVE_NOT_CHATTING" in block
    assert "s === 'idle'" in block
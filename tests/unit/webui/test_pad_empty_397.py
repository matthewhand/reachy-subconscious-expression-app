"""#397 — Active pad empty-state honest for unknown/offline."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_pad_empty_unknown_waiting():
    src = JS.read_text()
    block = src.split("activeLiveEmptyCopy() {", 1)[1].split("},", 1)[0]
    assert "unknown" in block
    assert "Waiting for guardian" in block
    assert "not confirmed awake" in block
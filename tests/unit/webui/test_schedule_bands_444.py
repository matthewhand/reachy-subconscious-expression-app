"""#444 — glance scheduleBands for a quiet window."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_schedule_bands_built():
    src = JS.read_text()
    block = src.split("const windows = start < end", 1)[1].split("const isQuiet", 1)[0]
    assert "scheduleBands = windows.filter" in block
    assert "key: 'quiet'" in block
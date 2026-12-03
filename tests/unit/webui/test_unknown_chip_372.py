"""#372 — unknown lifecycle chip is neutral, not chip--awake."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_unknown_chip_neutral():
    src = JS.read_text()
    block = src.split("activeLiveChipClass() {", 1)[1].split("},", 1)[0]
    # unknown/offline returns '' (neutral) before chip--awake
    assert "s === 'unknown'" in block
    assert "return ''" in block
"""#352 — guard_express help does not claim a non-existent Guard-tab picker."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
REG = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "settings_registry.py"
)


def test_guard_express_help_no_phantom_picker():
    src = REG.read_text()
    block = src.split('key="guard_express"', 1)[1].split("Setting(", 1)[0]
    assert "Guard tab" not in block
    assert "random order" in block
"""#409 — inventory of announce_engine='piper' pins (narrator only)."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "reachy_subconscious_expression_app"


def test_piper_pins_only_in_narrator():
    pins = []
    for f in PKG.rglob("*.py"):
        for m in re.finditer(r'announce_engine="piper"', f.read_text()):
            pins.append(f.relative_to(REPO).as_posix())
    assert pins, "expected at least one pin"
    assert all("narrator/" in p for p in pins), pins
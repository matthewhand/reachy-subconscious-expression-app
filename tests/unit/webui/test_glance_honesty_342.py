"""#342 — glance never claims Active/Awake when robotState is unknown/offline."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "static"
    / "glance_mode.js"
)


def test_unknown_offline_before_awake_copy():
    src = JS.read_text()
    # activeHint must short-circuit unknown/offline before any Awake copy.
    block = src.split("activeHint() {", 1)[1].split("},", 1)[0]
    assert "unknown" in block.lower()
    assert "offline" in block.lower()
    # the unknown branch returns a waiting message, not Awake
    assert "waiting for guardian" in block.lower()
"""#364 — glance NOW badge only for confirmed live lifecycle."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_now_badge_requires_confirmed_lifecycle():
    src = JS.read_text()
    block = src.split("lifecycleConfirmed() {", 1)[1].split("},", 1)[0]
    assert "unknown" in block
    assert "wsConnected === false" in block
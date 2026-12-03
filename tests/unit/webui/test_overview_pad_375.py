"""#375 — overview strip and Active pad share robotState (verify)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_shared_robot_state():
    src = JS.read_text()
    assert src.count("robotState: null") == 1
    assert "liveMode: liveSeed" in src
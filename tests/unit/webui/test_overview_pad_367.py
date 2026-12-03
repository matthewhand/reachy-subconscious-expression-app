"""#367 — glance overview strip and Active pad share robotState."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "glance_mode.js"
)


def test_single_robot_state_source():
    src = JS.read_text()
    # one robotState field + one liveMode field drive both nodes
    assert "robotState: null" in src
    assert "liveMode: liveSeed" in src
    # no separate overview state field
    assert "overviewState" not in src
"""#373 — 'Behaviour' is one section among five, not four IA nodes."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SERVER = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "server.py"
)


def test_behaviour_not_four_nodes():
    src = SERVER.read_text()
    # nav uses Core (not Core & behaviour) and distinct groups
    assert '("settings", "Core")' in src
    assert "Core & behaviour" not in src
    # Behaviour is one section label, not a nav group
    assert '("behaviour", "Behaviour"' not in src
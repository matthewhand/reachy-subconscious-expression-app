"""Issue #40 — post-alert head reset must call _pan_to with positional dur."""

from __future__ import annotations

import inspect
from pathlib import Path

from reachy_subconscious_expression_app.guardian import orchestrator


def test_reset_head_to_neutral_uses_positional_pan_duration():
    src = Path(inspect.getfile(orchestrator.Guardian)).read_text(encoding="utf-8")
    start = src.index("def _reset_head_to_neutral")
    chunk = src[start:src.index("def _center_to_neutral", start)]
    assert "_pan_to(0.0, pose, 1.0)" in chunk
    assert "duration_s=" not in chunk

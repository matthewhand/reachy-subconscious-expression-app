"""#355 — ambient meta line renders null RMS as — not 0.000."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_meta_null_rms_dash():
    src = JS.read_text()
    block = src.split("function renderMeta", 1)[1].split("return div;", 1)[0]
    assert "rms != null" in block
    assert "'—'" in block
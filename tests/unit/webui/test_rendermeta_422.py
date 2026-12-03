"""#422 — offline test for ambient_chart renderMeta honesty."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_rendermeta_null_rms_and_class_fallback():
    src = JS.read_text()
    block = src.split("function renderMeta", 1)[1].split("return div;", 1)[0]
    # null RMS -> dash
    assert "rms != null" in block and "'—'" in block
    # unknown class -> muted fallback
    assert "CLASS_COLOR[lastClass] || 'var(--muted)'" in block
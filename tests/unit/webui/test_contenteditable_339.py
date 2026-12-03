"""#339 — glance contenteditable is >=16px (no iOS focus zoom)."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STYLE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "style.css"
)


def test_catalog_search_is_16px():
    css = STYLE.read_text()
    # .catalog-search block must set font-size: 16px
    block = css.split(".catalog-search {", 1)[1].split("}", 1)[0]
    assert "font-size: 16px" in block
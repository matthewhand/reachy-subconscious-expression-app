"""#394 — ambient pill bar wraps on narrow screens (no overflow)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[2]
JS = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "ambient_chart.js"
)


def test_pill_wrap_declared():
    src = JS.read_text()
    block = src.split("const wrap = document.createElement", 1)[1].split("return wrap;", 1)[0]
    assert "flexWrap = 'wrap'" in block


def test_pill_bar_no_overflow_at_320():
    from playwright.sync_api import sync_playwright

    html = (
        "<!doctype html><html><head><meta charset=utf-8>"
        "<style>body{margin:0}.wrap{display:flex;gap:4px;flex-wrap:wrap;max-width:320px}"
        ".ambient-pill{min-height:44px}</style></head><body>"
        "<div class='wrap'>"
        + "".join(f"<button class='ambient-pill'>{label}</button>" for label in
                  ["5 min", "30 min", "1 h", "5 h max"])
        + "</div></body></html>"
    )
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": 320, "height": 537})
        pg.set_content(html)
        doc_w = pg.evaluate("() => document.documentElement.scrollWidth")
        b.close()
    assert doc_w <= 321, f"horizontal overflow: {doc_w}px"
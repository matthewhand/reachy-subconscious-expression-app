"""#331 — ambient window pills reach 44px on phones."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[2]
STYLE = (
    REPO / "reachy_subconscious_expression_app" / "webui" / "static" / "style.css"
)


@pytest.mark.parametrize("w,h", [(320, 537), (390, 844)])
def test_ambient_pill_44px_on_phone(w, h):
    from playwright.sync_api import sync_playwright

    css = STYLE.read_text()
    html = (
        "<!doctype html><html><head><meta charset=utf-8>"
        f"<style>{css}</style></head><body>"
        "<div class='ambient-pills'>"
        "<button class='ambient-pill'>5 min</button>"
        "<button class='ambient-pill'>1 h</button>"
        "</div></body></html>"
    )
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": w, "height": h})
        pg.set_content(html)
        heights = pg.evaluate(
            "() => [...document.querySelectorAll('.ambient-pill')].map(e => e.getBoundingClientRect().height)"
        )
        b.close()
    assert min(heights) >= 44.0, f"{w}x{h}: ambient pill {min(heights)}px < 44px"
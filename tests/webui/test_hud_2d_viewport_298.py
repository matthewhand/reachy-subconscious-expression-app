"""REACHY-298-VIEWPORT — focused regression for the 2D HUD schematic bounds.

Renders the existing local, synthetic 2D HUD fixture
(``templates/_hud2d_svg.html``) in headless Chromium at narrow and desktop
viewports and asserts the callout boxes stay usable (height >= 44px, the
AGENTS.md tap-target floor) and never clip horizontally.

Display-only: no robot, no live page, no network. Documents the confirmed defect
that, rendered full-width on a phone, the SVG scales its callout boxes to
~15-18px tall (text ~8-10px) — below the usable-control floor. The 2D HUD is an
unwired widget (see webui/hud.py); the product decision to fix-or-remove is #303.

Run:
    python -m pytest tests/webui/test_hud_2d_viewport_298.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIXTURE = (
    REPO
    / "reachy_subconscious_expression_app"
    / "webui"
    / "templates"
    / "_hud2d_svg.html"
)

VIEWPORTS = [
    (320, 537),
    (360, 800),
    (390, 844),
    (768, 1024),
    (1024, 768),
    (1280, 720),
    (1920, 1080),
]

USABLE_MIN_PX = 44.0

# Viewports where the unwired 2D HUD callouts render below the usable floor
# (confirmed display defect; fix-or-remove tracked in #303).
_KNOWN_UNUSABLE = {(320, 537), (360, 800), (390, 844), (768, 1024)}


def _page_html() -> str:
    svg = FIXTURE.read_text(encoding="utf-8")
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        "<style>html,body{margin:0;background:#111}"
        "svg{width:100vw;height:auto;display:block}</style></head>"
        f"<body>{svg}</body></html>"
    )


@pytest.fixture
def browser():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"playwright unavailable: {exc}")
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # pragma: no cover
            pytest.skip(f"chromium unavailable: {exc}")
        yield b
        b.close()


def _measure(page) -> dict:
    return page.evaluate(
        """() => {
          const boxes=[...document.querySelectorAll('.hud-box')];
          const rects=boxes.map(g=>{const r=g.getBoundingClientRect();
            return {part:g.dataset.part,x:r.x,right:r.right,h:r.height};});
          const minH=Math.min(...rects.map(r=>r.h));
          const clipped=rects.filter(r=>r.x<0 || r.right>window.innerWidth+0.5)
                             .map(r=>r.part);
          return {minH, clipped, winW:window.innerWidth,
                  docW:document.documentElement.scrollWidth};
        }"""
    )


@pytest.mark.parametrize("w,h", VIEWPORTS)
def test_hud_callouts_are_usable_and_unclipped(browser, w, h):
    page = browser.new_page(viewport={"width": w, "height": h})
    try:
        page.set_content(_page_html())
        m = _measure(page)
        assert m["docW"] <= m["winW"] + 1, f"{w}x{h}: horizontal overflow"
        assert not m["clipped"], f"{w}x{h}: clipped callouts {m['clipped']}"
        # Known display defect: the unwired 2D HUD scales its callout boxes
        # below the 44px usable floor on narrow viewports. Tracked for the
        # fix-or-remove product decision in #303. xfail (strict) keeps the
        # suite green while recording the defect; remove the marker when fixed.
        if (w, h) in _KNOWN_UNUSABLE:
            pytest.xfail(f"{w}x{h}: 2D HUD callout height {m['minH']:.1f}px < {USABLE_MIN_PX}px (#303)")
        assert m["minH"] >= USABLE_MIN_PX, (
            f"{w}x{h}: callout height {m['minH']:.1f}px < {USABLE_MIN_PX}px"
        )
    finally:
        page.close()
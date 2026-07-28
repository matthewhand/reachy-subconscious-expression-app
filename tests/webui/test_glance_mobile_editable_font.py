"""glance-mobile-a11y-touch-3: contenteditable catalog/TTS fields must not
trigger iOS focus-zoom (font-size < 16px) and stay touch-friendly.

Contract:
  * style.css defines .catalog-search (or a max-width:600px override) with
    font-size >= 16px;
  * mobile touch targets keep min-height >= 44px for catalog-search /
    puppet-tts-input;
  * glance keeps data-testid puppet-tts-input + express-catalog-filter as
    contenteditable (live pages forbid bare <input>).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

STYLE_CSS = Path(server.__file__).resolve().parent / "static" / "style.css"


@pytest.fixture
def client():
    return TestClient(server.app)


def _css_block(css: str, selector: str) -> str | None:
    """Return the first declaration block for an exact selector match."""
    # Match ".catalog-search {" but not ".catalog-search:focus {"
    pat = re.compile(
        rf"(?<![\w.-]){re.escape(selector)}\s*\{{([^}}]*)\}}",
        re.MULTILINE,
    )
    m = pat.search(css)
    return m.group(1) if m else None


def _px_decl(block: str, prop: str) -> float | None:
    m = re.search(
        rf"{re.escape(prop)}\s*:\s*([0-9]+(?:\.[0-9]+)?)px\b",
        block,
        re.IGNORECASE,
    )
    return float(m.group(1)) if m else None


def _mobile_section(css: str) -> str:
    """Body of the primary @media (max-width: 600px) block (outer braces)."""
    m = re.search(
        r"@media\s*\(\s*max-width\s*:\s*600px\s*\)\s*\{",
        css,
    )
    assert m, "expected @media (max-width: 600px) in style.css"
    start = m.end()
    depth = 1
    i = start
    while i < len(css) and depth:
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
        i += 1
    return css[start : i - 1]


def _effective_catalog_search_font_px(css: str) -> float:
    """font-size for .catalog-search: mobile override wins, else base rule."""
    mobile = _mobile_section(css)
    for block in (
        _css_block(mobile, ".catalog-search"),
        _css_block(mobile, ".catalog-search, .puppet-tts-input"),
        _css_block(mobile, ".puppet-tts-input, .catalog-search"),
        _css_block(css, ".catalog-search"),
    ):
        if not block:
            continue
        px = _px_decl(block, "font-size")
        if px is not None:
            return px
    raise AssertionError(
        ".catalog-search has no font-size in base rule or mobile override"
    )


def test_catalog_search_font_size_at_least_16px():
    """iOS zooms focused fields with font-size < 16px; keep ≥16."""
    css = STYLE_CSS.read_text(encoding="utf-8")
    px = _effective_catalog_search_font_px(css)
    assert px >= 16.0, f".catalog-search font-size {px}px must be >= 16px"


def test_mobile_catalog_search_min_height_at_least_44px():
    """Touch target: catalog-search / puppet TTS ≥44px on narrow viewports."""
    css = STYLE_CSS.read_text(encoding="utf-8")
    mobile = _mobile_section(css)
    base = _css_block(css, ".catalog-search") or ""
    puppet = _css_block(css, ".puppet-tts-input") or ""

    # Prefer explicit mobile override for catalog-search min-height.
    mobile_cat = _css_block(mobile, ".catalog-search") or ""
    mobile_both = (
        _css_block(mobile, ".catalog-search, .puppet-tts-input")
        or _css_block(mobile, ".puppet-tts-input, .catalog-search")
        or ""
    )

    cat_min = (
        _px_decl(mobile_cat, "min-height")
        or _px_decl(mobile_both, "min-height")
        or _px_decl(base, "min-height")
    )
    puppet_min = (
        _px_decl(mobile_both, "min-height")
        or _px_decl(_css_block(mobile, ".puppet-tts-input") or "", "min-height")
        or _px_decl(puppet, "min-height")
    )

    assert cat_min is not None and cat_min >= 44.0, (
        f".catalog-search min-height {cat_min} must be >= 44px (mobile or base)"
    )
    assert puppet_min is not None and puppet_min >= 44.0, (
        f".puppet-tts-input min-height {puppet_min} must be >= 44px"
    )


def test_glance_puppet_and_catalog_filter_remain_contenteditable(client):
    """Live contract: TTS + express filter stay contenteditable fields."""
    r = client.get("/glance?mode=puppet")
    assert r.status_code == 200
    html = r.text

    for testid in ("puppet-tts-input", "express-catalog-filter"):
        # Find the opening tag that carries the testid.
        m = re.search(
            rf"<([a-zA-Z0-9]+)([^>]*\bdata-testid=\"{re.escape(testid)}\"[^>]*)>",
            html,
        )
        assert m, f"missing data-testid={testid} on glance"
        attrs = m.group(2)
        assert re.search(r"\bcontenteditable\s*=", attrs), (
            f"{testid} must remain contenteditable"
        )
        assert 'contenteditable="false"' not in attrs

    # Must not disable zoom via maximum-scale (a11y anti-pattern).
    assert "maximum-scale=1" not in html
    assert "user-scalable=no" not in html

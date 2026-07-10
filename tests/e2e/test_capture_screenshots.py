"""M33 — capture full-page screenshots of every WebUI tab.

Doubles as a smoke test (each page must render at 200) AND as the
source-of-truth for screenshots referenced by USER_GUIDE.md in the
docs repo.

Run via:
    REACHY_CAPTURE_SCREENSHOTS=1 pytest tests/e2e/test_capture_screenshots.py

Output: writes a PNG per tab to either
    $REACHY_SCREENSHOTS_DIR  (if set)
or
    ~/reachy-boot/screenshots/  (default, matches docs repo)

When you regenerate, commit the diff in the docs repo so the guide
images stay current with the live UI.

Skipped unless REACHY_CAPTURE_SCREENSHOTS=1 (2026-06-10): live-data
widgets (charts, uptime counters) make every capture byte-differ, so a
routine full-suite run perpetually dirtied the docs repo with rendering
jitter. Regeneration is now an explicit act, like the docs commit it
feeds. The render-at-200 smoke coverage lives on in the other e2e suites.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def _has_playwright_browser() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    cache = Path.home() / ".cache" / "ms-playwright"
    return cache.exists() and any(p.name.startswith("chromium") for p in cache.iterdir())


pytestmark = [
    pytest.mark.skipif(
        not _has_playwright_browser(),
        reason="playwright + chromium not installed",
    ),
    pytest.mark.skipif(
        os.environ.get("REACHY_CAPTURE_SCREENSHOTS") != "1",
        reason="screenshot regeneration is explicit — set "
               "REACHY_CAPTURE_SCREENSHOTS=1 (captures byte-differ every "
               "run and dirty the docs repo)",
    ),
]


# Every page in nav order (NAV_GROUPS then SETTINGS_NAV in webui/server.py)
# — order matters for the user guide layout. Live tabs first, then the
# Settings area sections in their sub-nav order.
TABS = [
    # Live (motors/express folded into glance puppet; diary not a top tab)
    "glance", "overview", "signals", "guard",
    # Settings — General / Models & voice / Identity / Extend
    "settings",
    "backends", "voice", "prompts",
    "personas", "wake_words", "credentials",
    "tools", "skills", "agents", "mcp_bridges", "integrations",
]


def _output_dir() -> Path:
    env = os.environ.get("REACHY_SCREENSHOTS_DIR")
    if env:
        return Path(env)
    # Default: the docs repo (so the user guide pulls fresh PNGs every CI)
    return Path.home() / "reachy-boot" / "screenshots"


@pytest.fixture(scope="module")
def screenshots_dir() -> Path:
    out = _output_dir()
    out.mkdir(parents=True, exist_ok=True)
    return out


@pytest.mark.parametrize("tab", TABS)
def test_capture_tab(live_server, browser_context, screenshots_dir, tab):
    """Hit each tab, screenshot the full page, assert it rendered + the PNG was written."""
    page = browser_context.new_page()
    try:
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(f"{live_server}/{tab}")
        page.wait_for_load_state("networkidle", timeout=8000)
        # Give Alpine.js + any tojson initial state a moment to settle
        page.wait_for_timeout(500)
        out = screenshots_dir / f"{tab}.png"
        page.screenshot(path=str(out), full_page=True)
        assert out.exists(), f"screenshot missing: {out}"
        assert out.stat().st_size > 5_000, f"screenshot too small (render failed?): {out}"
    finally:
        page.close()


def test_all_tabs_captured(screenshots_dir):
    """Sanity: after the parametrized captures, every TAB has a PNG."""
    missing = [t for t in TABS if not (screenshots_dir / f"{t}.png").exists()]
    assert not missing, f"missing screenshots: {missing}"

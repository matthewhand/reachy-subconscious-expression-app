"""E2E for M31 — model picker UI on /backends.

Drives the dropdown + freeform input + save + (live) test button.
The live HF probe requires explicit opt-in plus a usable token file.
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


pytestmark = pytest.mark.skipif(
    not _has_playwright_browser(),
    reason="playwright + chromium not installed",
)


def test_backends_page_shows_model_picker(live_server, page):
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h3:has-text('LLM model')")
    # The catalog dropdown is present + has the default model id pre-selected
    assert page.locator("select").count() >= 1
    assert "Llama-3.3-70B-Instruct" in page.content()
    # Tier groups render
    for tier in ("fast tier", "medium tier", "slow tier", "reasoning tier"):
        assert tier in page.content()


def test_dropdown_change_then_save_persists(live_server, page):
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h3:has-text('LLM model')")
    select = page.locator("select").first
    # Pick a different curated model
    select.select_option("openai/gpt-oss-20b")

    with page.expect_response(lambda r: r.url.endswith("/backends/model")):
        page.locator("button:has-text('Save')").click()
    page.wait_for_selector("text=✓ saved", timeout=3000)

    # Reload — the new selection persists into the rendered Current: chip
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h3:has-text('LLM model')")
    # The Alpine `selected` initial state comes from `current_model` server-side
    assert "openai/gpt-oss-20b" in page.content()


def test_custom_freeform_overrides_catalog(live_server, page):
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h3:has-text('LLM model')")

    custom_input = page.locator("input[placeholder*='overrides catalog']")
    custom_input.fill("my-org/private-Model-7B")
    page.get_by_role("button", name="Apply", exact=True).click()

    with page.expect_response(lambda r: r.url.endswith("/backends/model")):
        page.locator("button:has-text('Save')").click()
    page.wait_for_selector("text=✓ saved", timeout=3000)

    page.goto(f"{live_server}/backends")
    assert "my-org/private-Model-7B" in page.content()


def _hf_token_usable() -> bool:
    """True only when an HF token exists AND (if it's an OAuth JWT) isn't expired.

    The live-probe test used to gate on file existence alone; an expired
    `hf_oauth_...` JWT then guaranteed a 502 from the upstream 401 (seen
    2026-06-10). Decode the JWT `exp` claim locally — no network — and skip
    honestly instead. Plain `hf_...` API tokens have no exp; assume usable.
    """
    tok_file = Path.home() / ".cache" / "huggingface" / "token"
    if not tok_file.exists():
        return False
    tok = tok_file.read_text().strip()
    if not tok.startswith("hf_oauth_"):
        return True
    import base64
    import json
    import time
    try:
        payload = tok.removeprefix("hf_oauth_").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"]) > time.time()
    except Exception:
        return True  # unparseable — let the test itself report what's wrong


@pytest.mark.skipif(
    os.environ.get("REACHY_TEST_LIVE_HF") != "1" or not _hf_token_usable(),
    reason="live HF probe requires REACHY_TEST_LIVE_HF=1 and a usable token",
)
def test_test_button_probes_real_hf_model(live_server, page):
    """Click the Test button against a known-good curated model. Asserts the
    DOM shows the tool-call result block. Slow — ~3-5 s.
    """
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h3:has-text('LLM model')")

    # Use a fast curated model
    page.locator("select").first.select_option("meta-llama/Llama-3.3-70B-Instruct")

    with page.expect_response(
        lambda r: r.url.endswith("/backends/model/test"),
        timeout=40_000,
    ) as resp_info:
        page.locator("button:has-text('test (live probe + tool-call)')").click()
    resp = resp_info.value
    assert resp.status == 200, f"test route returned {resp.status}: {resp.text()}"

    # The DOM should now show the success row + tool_call summary
    page.wait_for_selector("strong:has-text('chat + tool-call OK')", timeout=5000)
    assert "get_weather" in page.content()

"""E2E for M31 — model picker UI on /backends.

Drives the dropdown + freeform input + save + (live) test button.
The live HF probe is gated on the HF token file existing.
"""

from __future__ import annotations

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
    page.wait_for_selector("h2:has-text('LLM model')")
    # The catalog dropdown is present + has the default model id pre-selected
    assert page.locator("select").count() >= 1
    assert "Llama-3.3-70B-Instruct" in page.content()
    # Tier groups render
    for tier in ("fast tier", "medium tier", "slow tier", "reasoning tier"):
        assert tier in page.content()


def test_dropdown_change_then_save_persists(live_server, page):
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h2:has-text('LLM model')")
    select = page.locator("select").first
    # Pick a different curated model
    select.select_option("openai/gpt-oss-20b")

    with page.expect_response(lambda r: r.url.endswith("/backends/model")):
        page.locator("button:has-text('save selection')").click()
    page.wait_for_selector("text=✓ saved", timeout=3000)

    # Reload — the new selection persists into the rendered Current: chip
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h2:has-text('LLM model')")
    # The Alpine `selected` initial state comes from `current_model` server-side
    assert "openai/gpt-oss-20b" in page.content()


def test_custom_freeform_overrides_catalog(live_server, page):
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h2:has-text('LLM model')")

    custom_input = page.locator("input[placeholder*='overrides catalog']")
    custom_input.fill("my-org/private-Model-7B")
    page.locator("button:has-text('use this')").click()

    with page.expect_response(lambda r: r.url.endswith("/backends/model")):
        page.locator("button:has-text('save selection')").click()
    page.wait_for_selector("text=✓ saved", timeout=3000)

    page.goto(f"{live_server}/backends")
    assert "my-org/private-Model-7B" in page.content()


@pytest.mark.skipif(
    not (Path.home() / ".cache" / "huggingface" / "token").exists(),
    reason="no HF token; can't run the live model probe",
)
def test_test_button_probes_real_hf_model(live_server, page):
    """Click the Test button against a known-good curated model. Asserts the
    DOM shows the tool-call result block. Slow — ~3-5 s.
    """
    page.goto(f"{live_server}/backends")
    page.wait_for_selector("h2:has-text('LLM model')")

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

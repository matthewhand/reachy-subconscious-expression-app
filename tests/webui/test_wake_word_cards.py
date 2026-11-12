"""Check the same wake-word settings and save path on phone and desktop."""

from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from reachy_subconscious_expression_app.guardian import orchestrator  # noqa: E402
from reachy_subconscious_expression_app.wakewords import armed_set, mode_map  # noqa: E402
from reachy_subconscious_expression_app.webui import state_source  # noqa: E402
from tests.webui import test_settings_touch as touch  # noqa: E402
from tests.webui.test_settings_touch import SHOTS, browser, settings_browser  # noqa: E402,F401


@pytest.fixture
def wake_page(settings_browser, monkeypatch):
    monkeypatch.setattr(touch, "PAGES", (*touch.PAGES, "/wake_words"))
    monkeypatch.setattr(orchestrator, "resolve_wake_models", lambda: ["okay_nabu"])
    monkeypatch.setattr(armed_set, "effective_default", lambda _models: "okay_nabu")
    monkeypatch.setattr(mode_map, "effective_modes", lambda: {
        "okay_nabu": "expressive_chat", "hey_jarvis": "idle",
    })
    monkeypatch.setattr(state_source, "wake_words", lambda **kwargs: [
        state_source.WakeWord("okay_nabu", "microWakeWord", True),
        state_source.WakeWord("hey_jarvis", "microWakeWord", False),
        state_source.WakeWord("stop", "microWakeWord", False, is_stop=True),
    ])
    return settings_browser


@pytest.mark.parametrize("width,height", [(320, 537), (390, 844), (1280, 720)])
def test_wake_word_rows_and_save(wake_page, width, height):
    page, errors, writes = wake_page("/wake_words", width, height)
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    cards = page.locator(".wake-words tbody tr")
    assert cards.count() == 3
    if width <= 700:
        assert cards.first.evaluate("node => getComputedStyle(node).display") == "grid"
        assert page.locator(".wake-words-scroll").evaluate("node => node.scrollWidth <= node.clientWidth")
        assert page.locator(".wake-help").evaluate("node => !node.open")
        assert cards.first.locator(".wake-card-label:visible").count() == 7
    else:
        assert cards.first.evaluate("node => getComputedStyle(node).display") == "table-row"
        assert page.locator(".wake-words thead").is_visible()

    assert page.get_by_test_id("wake-toggle-stop").is_disabled()
    page.get_by_test_id("wake-toggle-hey_jarvis").check()
    page.get_by_test_id("wake-default-hey_jarvis").check()
    with page.expect_response(lambda r: r.url.endswith("/wake_words/armed") and r.request.method == "POST") as saved:
        page.get_by_test_id("wake-save").click()
    assert saved.value.request.post_data_json["armed"] == ["okay_nabu", "hey_jarvis"]
    assert saved.value.request.post_data_json["default"] == "hey_jarvis"
    assert writes == [("POST", "/wake_words/armed")]
    assert not errors
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=f"{SHOTS}/wake-words-{width}.png", animations="disabled",
                        mask=[page.get_by_test_id("topbar-thumb-img")])

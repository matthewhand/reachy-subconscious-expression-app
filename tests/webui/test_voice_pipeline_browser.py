"""Verify the settings card in Chromium without robot hardware."""
import pytest

from .test_workspace_ui_68 import base_url, browser, VIEWPORTS  # noqa: F401


@pytest.mark.parametrize(("name", "width", "height"), [
    ("phone320", 320, 537), *[(n, w, h) for n, w, h, _ in VIEWPORTS],
])
def test_auto_lists_selected_pipecat_pipeline(base_url, browser, monkeypatch, name, width, height):
    from reachy_subconscious_expression_app.core import live_contracts, user_settings

    monkeypatch.setattr(live_contracts, "read_voice_path", lambda **kw: {
        "voice_path": "pipecat",
        "pipeline_catalog": {
            "active": "main",
            "pipelines": [{"id": "main", "stt": "asr", "llm": "chat", "tts": "speech"}],
        },
    })
    user_settings.set_value("voice_mode", "auto")
    context = browser.new_context(viewport={"width": width, "height": height})
    try:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base_url + "/settings", wait_until="domcontentloaded")
        card = page.get_by_test_id("setting-voice_backend")
        card.get_by_test_id("voice_backend-auto").wait_for()
        assert card.get_by_test_id("voice_backend-auto").is_checked()
        listed = card.get_by_test_id("voice-pipeline-catalog")
        assert "main (selected) · asr → chat → speech" in listed.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".btn-estop").first.is_visible()
        assert not errors
    finally:
        context.close()


def test_auto_refreshes_sanitized_failure_without_reopening_settings(base_url, browser, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts, user_settings

    snapshot = {"voice_path": "pipecat"}
    monkeypatch.setattr(live_contracts, "read_voice_path", lambda **kw: snapshot.copy())
    user_settings.set_value("voice_mode", "auto")
    page = browser.new_page(viewport={"width": 320, "height": 537})
    try:
        page.goto(base_url + "/settings", wait_until="domcontentloaded")
        page.get_by_text("Reachy checks the server when a conversation starts.").wait_for()
        snapshot.update(voice_path="pipecat_unavailable", pipeline_error="media",
                        reason="private exception details")
        error = page.get_by_test_id("voice-pipeline-error")
        error.wait_for(state="visible", timeout=8000)
        assert "WebRTC audio" in error.inner_text()
        assert "private exception details" not in page.get_by_test_id("setting-voice_backend").inner_text()
        snapshot.clear()
        snapshot.update(voice_path="pipecat", pipeline_catalog={"legacy": True})
        page.get_by_text("Using the default pipeline on an older Pipecat server.").wait_for(timeout=8000)
        assert not error.is_visible()
    finally:
        page.close()


def test_pinned_worker_status_updates_with_a_saved_local_backend(base_url, browser):
    from reachy_subconscious_expression_app.core import live_contracts, user_settings

    user_settings.set_value("voice_mode", "local")
    live_contracts.write_voice_path("haru", worker_status="haru_connecting")
    page = browser.new_page(viewport={"width": 320, "height": 537})
    requests = []
    page.on("request", lambda request: requests.append(request.method))
    try:
        page.goto(base_url + "/settings", wait_until="domcontentloaded")
        card = page.get_by_test_id("setting-voice_backend")
        assert card.get_by_test_id("voice_backend-local").is_checked()
        card.get_by_text("Connecting to Haru.", exact=True).wait_for()
        live_contracts.write_voice_path(
            "gpt_live", worker_status="fallback_connected", reason="private provider detail",
        )
        card.get_by_text("Haru failed. Private GPT-Live fallback connected.", exact=True).wait_for(
            timeout=8000,
        )
        assert "private provider detail" not in card.inner_text()
        live_contracts.write_voice_path("haru", worker_status="haru_connected")
        card.get_by_text("Haru connected.", exact=True).wait_for(timeout=8000)
        assert not card.get_by_text("Haru failed.", exact=False).is_visible()
        assert card.get_by_test_id("voice_backend-local").is_checked()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".btn-estop").first.is_visible()
        assert set(requests) <= {"GET"}
    finally:
        page.close()

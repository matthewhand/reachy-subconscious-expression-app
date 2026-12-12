"""Studio edits against a synthetic configuration service and intercepted state feed."""
from urllib.parse import parse_qsl, urlsplit

import pytest

from tests.webui import test_split_browser as harness

Session = harness.Session
browser = harness.browser

STUDIO = "/workbench/studio/"
PUT_DEFAULT = "/voice_profiles/default/default"


class StudioSession(Session):
    def __init__(self, chromium):
        super().__init__(chromium, 390, 844)
        self.data = super().responses()
        self.payloads = []
        self.profile = self.data["/voice_profiles"]["default"]
        self.profile["sources"]["tts"] = "env"
        self.data["/voice_profiles/options"]["options"]["pipeline"] = [
            {"id": "local", "label": "Device", "allowed": True, "egress": "device"},
            {"id": "pipecat", "label": "Pipecat", "allowed": True, "egress": "lan"},
            {"id": "blocked", "label": "Restricted", "allowed": False, "egress": "cloud"},
        ]

    def responses(self):
        return self.data

    def route(self, route):
        req = route.request
        if req.method == "GET":
            return super().route(route)
        path = urlsplit(req.url).path
        payload = (dict(parse_qsl(req.post_data)) if "form-urlencoded" in req.headers["content-type"]
                   else req.post_data_json)
        self.payloads.append(payload)
        if path == PUT_DEFAULT:
            for field, value in payload.items():
                if value:
                    self.profile["profile"][field] = value
                    self.profile["sources"][field] = "saved"
        elif path == "/personas/select":
            self.data["/personas/current"] = {"id": payload["name"], "name": "Nova"}
        elif path == "/prompts/save":
            self.data["/prompts/default"]["current"] = payload["text"]
        elif path in ("/primitives/animation_audio", "/notify/intro_pool_mode"):
            self.data[path].update(payload)
        return super().route(route)


@pytest.fixture
def studio(browser):
    client = StudioSession(browser)
    yield client
    client.context.close()
    assert not client.errors


def test_voice_draft_discard_and_apply(studio):
    studio.open(STUDIO + "voices")
    page = studio.page
    pipeline = page.get_by_label("Pipeline")
    assert pipeline.locator('option[value="blocked"]').evaluate("el => el.disabled")
    pipeline.select_option("pipecat")
    page.locator("#st-save").tap()
    studio.open(STUDIO + "voices")
    assert pipeline.input_value() == "pipecat"
    page.locator("#st-discard").tap()
    assert pipeline.input_value() == "local"
    pipeline.select_option("pipecat")
    page.locator("#st-review").tap()
    assert "Pipecat" in page.locator("#st-changes").inner_text()
    page.locator("#st-back").tap()
    page.locator("#st-review").tap()
    assert not studio.writes
    page.locator("#st-apply").tap()
    page.get_by_text("Configuration saved and verified.").wait_for()
    assert studio.writes == [("PUT", PUT_DEFAULT)]
    # Full replacement must retain saved overrides without freezing inherited TTS.
    assert studio.payloads == [dict(pipeline="pipecat", stt="local", llm="local",
                                    llm_fallback="local", tts="", diarizer="local", persona="local")]


def test_voice_draft_refuses_concurrent_change(studio):
    studio.open(STUDIO + "voices")
    page = studio.page
    page.get_by_label("Pipeline").select_option("pipecat")
    page.locator("#st-save").tap()
    page.locator("#st-review").tap()
    studio.profile["sources"]["stt"] = "env"
    page.locator("#st-apply").tap()
    page.get_by_text("Settings changed elsewhere.", exact=False).wait_for()
    studio.open(STUDIO + "voices")
    page.get_by_text("Discard this old draft", exact=False).wait_for()
    assert page.locator("#st-review").is_disabled()
    assert not studio.writes


@pytest.mark.parametrize("section,method,path,payload", [
    ("personas", "POST", "/personas/select", {"name": "nova"}),
    ("prompts", "POST", "/prompts/save", {"name": "Chat prompt", "text": "Test & check"}),
    ("audio", "PUT", "/primitives/animation_audio", {"pick_filter": "silent"}),
    ("intros", "POST", "/notify/intro_pool_mode", {"mode": "by_source"}),
])
def test_explicit_apply(studio, section, method, path, payload):
    studio.open(STUDIO + section)
    page = studio.page
    if section == "personas":
        page.get_by_text("Nova").tap()
    elif section == "prompts":
        page.locator("textarea").fill(payload["text"])
    elif section == "audio":
        page.get_by_label("Selection filter").select_option("silent")
    else:
        page.get_by_text("Match the sender").tap()
    page.locator("#st-review").tap()
    assert not studio.writes
    page.locator("#st-apply").tap()
    page.get_by_text("Configuration saved and verified.").wait_for()
    assert studio.writes == [(method, path)]
    assert studio.payloads == [payload]


def test_pose_and_shortlist_are_local(studio):
    studio.open(STUDIO + "poses")
    page = studio.page
    page.locator('[data-shot="sleep"]').tap()
    page.locator("#st-cover").tap()
    studio.open(STUDIO.rstrip("/"))
    assert page.locator("#st-portrait").get_attribute("src").endswith("/sleep.jpg")
    studio.open(STUDIO + "expressions")
    page.locator(".st-pick").first.tap()
    studio.open(STUDIO + "expressions")
    page.get_by_label("Collection").select_option("saved")
    assert page.locator(".st-pick[aria-pressed=true]").count() == 1
    assert not studio.writes

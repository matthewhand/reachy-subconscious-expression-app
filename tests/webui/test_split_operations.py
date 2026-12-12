"""Offline Chromium checks for the Operations timeline and diagnostic boundaries."""

import time

import pytest

from tests.webui import test_split_browser as harness

browser = harness.browser
session = harness.session
tap = harness.tap

OPS = "/workbench/operations"
PRIVATE = "synthetic-private-phrase"


def override(session, monkeypatch, data):
    defaults = session.responses
    monkeypatch.setattr(session, "responses", lambda: {**defaults(), **data})


@pytest.mark.parametrize("session", [(320, 537)], indirect=True)
def test_event_filtering_and_private_labels(session, monkeypatch):
    now = time.time()
    override(session, monkeypatch, {
        "/events": {"events": [
            {"kind": "dance", "lane": "moves", "ts": now - 10, "label": PRIVATE},
            {"kind": "wake", "lane": "sense", "ts": now - 7, "label": PRIVATE},
            {"kind": "voice", "lane": "sense", "ts": now - 5, "label": PRIVATE},
            {"kind": "notify", "lane": "say", "ts": now - 2, "label": PRIVATE},
        ]},
        "/events/modes": {"events": [
            {"kind": "wake", "source": "wake_word", "ts": now - 7},
            {"kind": "mode", "from": "active", "to": "guard", "ts": now - 1},
        ]},
    })
    session.open(OPS + "/events")
    page = session.page
    page.wait_for_selector("#ops-list li")
    titles = page.locator("#ops-list strong")
    assert titles.all_inner_texts() == [
        "Mode changed to Guard", "Notification delivered", "Speech received",
        "Wake word detected", "Dance played",
    ]
    for name, count in [("Voice", 2), ("Modes", 1), ("Motion", 1), ("Alerts", 1), ("All", 5)]:
        selector = f'[data-filter="{name}"]'
        page.locator(selector).evaluate("b => b.scrollIntoView({block: 'center'})")
        tap(page, selector)
        page.wait_for_selector(selector + '[aria-pressed="true"]')
        assert titles.count() == count
    assert PRIVATE not in page.content()
    assert not session.writes


def test_active_route_requires_fresh_call(session):
    session.open(OPS)
    page = session.page
    active = page.locator('[data-reading="active"]')
    saved = page.locator('[data-reading="preferred"]')
    page.wait_for_selector('[data-reading="active"][data-tone="live"]')
    assert active.inner_text() == "Haru"
    assert saved.inner_text() == "Pipecat"
    # voice_route discards a stale record before broadcasting a split frame.
    for online, alive, state, route in [
        (True, True, "LISTENING", None),
        (True, False, "IDLE", "Haru"),
        (False, True, "LISTENING", "Haru"),
    ]:
        session.state["guardian"].update(online=online, state=state)
        session.state["conscious"]["alive"] = alive
        session.state["voice_route"]["active"] = route
        session.push()
        page.wait_for_selector(f'[data-reading="guardian"]:text-is("{state.title() if online else "Unknown"}")')
        page.wait_for_selector('[data-reading="active"]:text-is("Unknown")')
        assert saved.inner_text() == "Pipecat"
    assert not session.writes


def test_diagnostics_hide_transcripts_and_endpoints(session, monkeypatch):
    override(session, monkeypatch, {
        "/api/status": {"services": [{"id": "network_tts", "status": "failed",
                                      "endpoint": PRIVATE, "error": PRIVATE}]},
        "/routing": {"engines": [{"engine": "tts", "kind": "network",
                                  "severity": "warn", "detail": PRIVATE}]},
        "/health/panel.json": {"ts": time.time(), "load": {"temp_c": 52},
                               "audio": {"speaker_underruns": 0},
                               "turns": [{"first_audio_s": 0.25, "heard": PRIVATE, "reply": PRIVATE}]},
    })
    page = session.page
    session.open(OPS + "/services")
    page.wait_for_selector("#ops-attempts dd")
    assert "Failed" in page.locator("#ops-attempts").inner_text()
    assert "Network" in page.locator("#ops-engines").inner_text()
    assert page.locator('[data-reading="temp"]').inner_text() == "52 °C"
    assert PRIVATE not in page.content()
    session.open(OPS + "/voice")
    page.wait_for_selector("#ops-turns strong")
    assert "0.25 s" in page.locator("#ops-turns").inner_text()
    assert page.locator('[data-reading="underruns"]').inner_text() == "0"
    assert PRIVATE not in page.content()
    assert not session.writes

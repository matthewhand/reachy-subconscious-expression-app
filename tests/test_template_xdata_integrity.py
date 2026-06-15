"""Regression guard: no Alpine x-data method body may leak into VISIBLE TEXT.

A stray double-quote inside an ``x-data="..."`` attribute (a code comment
with quotes, or a ``| tojson`` that emits ``"value"``) terminates the
attribute early and dumps the rest of the inline JS onto the page as text.
This shipped three times (guard.html code comment; motors.html
wake_models|tojson; voice.html key_last4|tojson) before it was caught by
eye. This test renders every WebUI page — including the data states that
TRIGGER the tojson breaks (populated wake_models, a set TTS key) — and
fails if any Alpine method body parses as element text rather than staying
inside its attribute.
"""
from __future__ import annotations

from html.parser import HTMLParser
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

PAGES = [
    "overview", "signals", "guard", "motors", "diary", "express", "settings",
    "backends", "voice", "prompts", "personas", "wake_words", "credentials",
    "tools", "skills", "agents", "mcp_bridges", "integrations",
]

# Substrings that only ever belong inside an attribute (x-data/@click) or a
# <script> — never in visible element text.
JS_MARKERS = ("=> ", "setInterval(", "catch (e)", "async ", "closeBrowse",
              "simulateWake", "addEventListener", ".then(")


class _LeakParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.leaks: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script:
            return
        for mk in JS_MARKERS:
            if mk in data and len(data.strip()) > 30:
                self.leaks.append(data.strip()[:80])
                break


def _assert_clean(html: str, page: str) -> None:
    p = _LeakParser()
    p.feed(html)
    assert not p.leaks, (
        f"/{page}: Alpine x-data JS leaked into visible text "
        f"(stray double-quote broke the x-data attribute): {p.leaks[:3]}"
    )


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.mark.parametrize("page", PAGES)
def test_page_has_no_xdata_text_leak(client, page):
    r = client.get("/" + page)
    assert r.status_code == 200, f"/{page} -> HTTP {r.status_code}"
    _assert_clean(r.text, page)


def test_voice_no_leak_when_network_key_is_set(client):
    """voice.html embeds key_last4 — the break only triggers when a key is
    set (key_last4 non-null), which the default render doesn't exercise."""
    import reachy_subconscious_expression_app.tts.engines as eng

    def _status():
        return {"available": True, "url": "http://x", "model": "tts-1",
                "voice": "alloy", "instructions": "", "key_set": True,
                "key_length": 51, "key_last4": "ab12"}

    with patch.object(eng, "network_status", _status):
        r = client.get("/voice")
    assert r.status_code == 200
    _assert_clean(r.text, "voice(key-set)")

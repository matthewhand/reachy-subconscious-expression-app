"""Issue #68 — leftover /glance defects from the #66 report."""

from __future__ import annotations

import re
from pathlib import Path

from reachy_subconscious_expression_app.webui import server

WEBUI = Path(server.__file__).parent
GLANCE = (WEBUI / "templates" / "glance.html").read_text()
JS = (WEBUI / "static" / "glance_mode.js").read_text()
CSS = (WEBUI / "static" / "style.css").read_text()


def _method(name: str) -> str:
    i = JS.index(name + "() {")
    return JS[i:i + 900]


def test_chat_toggle_is_not_labelled_like_the_chat_mode():
    tag = re.search(r'<button[^>]*data-testid="toggle-chat-gate"[\s\S]*?</button>', GLANCE).group(0)
    assert "Allow chat" in tag
    # the only plain "Chat" button left is the mode tab
    assert not re.search(r">\s*Chat\s*<span class=\"tog-state\"", GLANCE)


def test_locked_sleep_says_it_once_and_never_claims_listening():
    assert "asleep — locked'" in _method("sleepWakeBlockedText")
    badge = GLANCE[GLANCE.index('data-testid="sleep-locked-badge"'):][:420]
    assert "unlock sleep" in badge and "ignored until" not in badge
    count = _method("wakeArmedCountLabel")
    assert "ignored while locked" in count
    assert count.index("sleepLocked") < count.index("' · listening for '")


def test_side_panel_keeps_room_for_its_last_line():
    tail = CSS[CSS.rindex("Issue #66 — the side panel"):]
    assert "padding-bottom: 36px" in tail and "scrollbar-width: thin" in tail

"""Issue #59 — the header wake-word strip must not say "listening" while the
guardian reports the wake word disarmed or the e-stop is latched."""

from __future__ import annotations

import re
from pathlib import Path

BASE = (Path(__file__).resolve().parents[2]
        / "reachy_subconscious_expression_app/webui/templates/base.html")


def _fn(src: str, name: str) -> str:
    m = re.search(name + r"\(\) \{(.*?)\n    \},", src, re.S)
    assert m, name
    return m.group(1)


def test_brand_strip_shows_only_when_the_detector_is_live():
    src = BASE.read_text(encoding="utf-8")
    m = re.search(r'data-testid="brand-listening"(.*?)>', src, re.S)
    assert m and 'x-show="wakeLiveNow()"' in m.group(1)


def test_wake_live_now_requires_armed_and_no_estop():
    body = _fn(BASE.read_text(encoding="utf-8"), "wakeLiveNow")
    assert "wakeListeningShown()" in body
    assert "estopLatched()" in body
    assert "wake_word_armed === false" in body


def test_listening_text_is_empty_unless_live():
    src = BASE.read_text(encoding="utf-8")
    body = _fn(src, "wakeListeningText")
    assert body.strip().startswith("if (!this.wakeLiveNow()) return '';")
    title = _fn(src, "wakeListeningTitle")
    assert "e-stop latched" in title


def test_strip_and_title_never_claim_listening_while_sleep_locked_64():
    src = BASE.read_text(encoding="utf-8")
    assert "sleep_locked === true) return false" in _fn(src, "wakeLiveNow")
    assert "Sleep locked" in _fn(src, "wakeListeningTitle")

"""Issue #59 follow-up — the Glance Sleep panel must not say "say okay nabu"
while a wake word cannot work (e-stop latched, sleep lock, wake word disarmed
or switched off)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "reachy_subconscious_expression_app" / "webui"
GLANCE_JS = ROOT / "static" / "glance_mode.js"
GLANCE_HTML = ROOT / "templates" / "glance.html"


def _method(src: str, header: str) -> str:
    i = src.index(header)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"unbalanced {header}")


def test_template_uses_blocked_text_before_wake_phrase():
    html = GLANCE_HTML.read_text(encoding="utf-8")
    assert ("sleepWakeBlockedText() || ('asleep — say ' + wakeArmedPhrase() "
            "+ ' or tap Active')") in html


def test_live_payload_tracks_estop_and_armed():
    body = _method(GLANCE_JS.read_text(encoding="utf-8"), "applyLiveFromPayload(st) {")
    assert "this.estopLatchedLive = !!st.guardian.motor_estop" in body
    assert "this.wakeArmedLive = st.guardian.wake_word_armed" in body


def _render(state: dict) -> str:
    src = GLANCE_JS.read_text(encoding="utf-8")
    blocked = _method(src, "sleepWakeBlockedText() {")
    script = """
const o = Object.assign({
  estopLatchedLive: false, sleepLocked: false, wakeListening: true, wakeArmedLive: null,
  wakeArmedPhrase() { return 'okay nabu'; },
  %s,
}, %s);
console.log(o.sleepWakeBlockedText() || ('asleep — say ' + o.wakeArmedPhrase() + ' or tap Active'));
""" % (blocked, json.dumps(state))
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("state,expect", [
    ({}, "say okay nabu"),
    ({"wakeArmedLive": True}, "say okay nabu"),
    ({"estopLatchedLive": True}, "e-stopped"),
    ({"estopLatchedLive": True, "sleepLocked": True}, "e-stopped"),
    ({"sleepLocked": True}, "locked"),
    ({"wakeArmedLive": False}, "silent until Active"),
    ({"wakeListening": False}, "silent until Active"),
])
def test_sleep_line_matches_wake_reality(state, expect):
    text = _render(state)
    assert expect in text
    if expect != "say okay nabu":
        assert "okay nabu" not in text

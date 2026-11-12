"""Issue #54 — the Animated / Chat pads must post their OWN pad_view.

``selectView`` whitelisted only glance/watch/guard/puppet, so the buttons'
``selectView('animated'|'chat'); selectMode('active')`` was ignored and
selectMode snapped padView to 'statue' (posting wake:statue, which also hung
up a live chat). This drives the REAL ``selectView`` + ``selectMode`` method
bodies from glance_mode.js under node with a stub component.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

GLANCE_JS = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js")
GLANCE_HTML = Path("reachy_subconscious_expression_app/webui/templates/glance.html")


def _method(src: str, header: str) -> str:
    """Brace-matched source of an object-literal method starting at header."""
    i = src.index(header)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        c = src[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"unbalanced {header}")


def test_buttons_select_their_view_before_active():
    html = GLANCE_HTML.read_text()
    for v in ("statue", "animated", "chat"):
        assert f"selectView('{v}'); selectMode('active')" in html


def test_select_view_whitelists_active_pad_views_static():
    body = _method(GLANCE_JS.read_text(), "selectView(v) {")
    for v in ("statue", "animated", "chat", "glance", "watch", "guard", "puppet"):
        assert f"'{v}'" in body


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("view,conversation", [
    ("statue", False), ("animated", False), ("chat", True),
])
def test_pad_posts_its_own_view(view, conversation):
    src = GLANCE_JS.read_text()
    sel_view = _method(src, "selectView(v) {")
    sel_mode = _method(src, "async selectMode(m) {")
    script = """
const posted = [];
const base = {
  padView: 'glance', mode: 'active', liveMode: 'active', modePinned: false,
  guardEngaged: false, wakeDirty: false, desiredMode: null, puppetToolsOpen: false,
  isPending() { return true; },
  _chatAllowed() { return true; },
  async requestTransition(url, label, mode, body) { posted.push({url, body}); return true; },
  %s,
  %s,
};
const o = new Proxy(base, { get(t, k) { return (k in t) ? t[k] : (() => {}); } });
globalThis.window = {};
globalThis.document = { documentElement: { setAttribute() {} } };
(async () => {
  o.selectView(%s);
  await o.selectMode('active');
  console.log(JSON.stringify(posted));
})();
""" % (sel_view, sel_mode, json.dumps(view))
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stderr
    posted = json.loads(out.stdout.strip().splitlines()[-1])
    wakes = [p for p in posted if p["url"] == "/wake"]
    assert wakes, posted
    assert wakes[-1]["body"]["pad_view"] == view
    assert wakes[-1]["body"]["conversation"] is conversation

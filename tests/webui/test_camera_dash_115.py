"""Issue #115 — Score lanes stay up with live Camera; pop cards hug (no browser).

TDD: fail on the #114 layout until Score is not pinned to 200px (lanes
need ≥210px) and `.camwrap.live .cd-pop .cd-sec` beats the 5.5rem flex.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server

WS_CSS = Path("reachy_subconscious_expression_app/webui/static/workspace.css")
WS_JS = Path("reachy_subconscious_expression_app/webui/static/workspace.js")


@pytest.fixture
def client():
    return TestClient(server.app)


def test_live_camera_does_not_pin_score_to_mini_height():
    css = WS_CSS.read_text(encoding="utf-8")
    compact = css.replace(" ", "")
    assert "00 200px" not in css and "0 0 200px" not in css
    # Lanes need avail ≥ 160px inside the Score body (≈210px pane).
    assert "min-height:210px" in compact or "min-height:216px" in compact or "min-height:224px" in compact
    # Class-agnostic floor (not only :root[data-cls=laptop]).
    found = False
    for sel, body in re.findall(r"([^{]+)\{([^}]+)\}", css):
        if "data-cls=laptop" in sel or "data-p=score" not in sel:
            continue
        b = body.replace(" ", "")
        if "min-height:216px" in b or "min-height:210px" in b or "min-height:224px" in b:
            found = True
    assert found, "Score needs a class-agnostic min-height fallback"


def test_popover_card_rule_beats_live_dash_flex():
    css = WS_CSS.read_text(encoding="utf-8")
    assert ".camwrap.live .cd-pop .cd-sec" in css
    pop = css[css.index(".camwrap.live .cd-pop .cd-sec"):]
    compact = pop[:80].replace(" ", "")
    assert "flex:00auto" in compact or "flex:0 0 auto" in pop[:80]
    # Pop rule must come after the 5.5rem live-row rule.
    assert css.index(".camwrap.live .cd-pop .cd-sec") > css.index(".camwrap.live .camdash .cd-sec")


def test_rest_and_camera_dash_still_untouched(client, monkeypatch):
    written: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        live_contracts, "write_guardian_request",
        lambda verb, arg=None: written.append((verb, arg)) or True)
    r = client.post("/statue_rest")
    assert r.status_code == 200 and r.json()["action"] == "statue_rest"
    assert written == [(live_contracts.VERB_STATUE_REST, None)]
    dash = client.get("/debug/camera_dash")
    assert dash.status_code == 200
    assert set(dash.json()) >= {"mode", "peek", "wave", "tracking", "slack"}


def test_more_less_and_live_off_kept():
    js = WS_JS.read_text(encoding="utf-8")
    assert "Live off" in js and "More" in js and "Less" in js
    assert "aria-expanded" in js

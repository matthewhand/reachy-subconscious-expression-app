"""UX pass 2 — Agents tab status card.

The card leads the page with an answer (selected agent + verdict badge)
instead of the raw env dump. The verdict is the routing board's agents
probe, REUSED via ``routing.probe_row("agents")`` — never re-derived —
so this module asserts all three verdict states AND the reuse itself.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.agents import registry as ag_reg
from reachy_subconscious_expression_app.agents.hermes import HERMES_URL_ENV
from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui.routers import routing as routing_mod


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def isolated_agent_state(monkeypatch, tmp_path):
    monkeypatch.setattr(ag_reg, "DEFAULT_STATE_FILE", tmp_path / "agent.json")
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    return tmp_path / "agent.json"


def _badge(html: str) -> str:
    start = html.index('data-testid="agents-status-badge"')
    end = html.index("</span>", start) + len("</span>")
    return html[html.rindex("<span", 0, start):end]


# ---- the three verdict states ---------------------------------------------


def test_card_grey_not_configured_when_no_agent(client, isolated_agent_state):
    r = client.get("/agents")
    assert r.status_code == 200
    assert 'data-testid="agents-status-card"' in r.text
    assert ">not configured<" in _badge(r.text)
    start = r.text.index('data-testid="agents-status-selected"')
    assert ">none<" in r.text[start:r.text.index("</strong>", start)]


def test_card_green_ready_when_hermes_configured(client, isolated_agent_state,
                                                 monkeypatch):
    monkeypatch.setenv(HERMES_URL_ENV, "http://hermes.example")
    r = client.get("/agents")
    badge = _badge(r.text)
    assert ">ready<" in badge
    assert "badge--active" in badge  # M108 unified green "active" state
    start = r.text.index('data-testid="agents-status-selected"')
    assert ">hermes<" in r.text[start:r.text.index("</strong>", start)]
    assert ">yes</span>" in r.text[r.text.index('data-testid="agents-status-configured"'):]


def test_card_red_when_selected_but_unconfigured(client, isolated_agent_state):
    """M83 state: hermes selected + force-enabled in the state file but no
    HERMES_URL — probe says unavailable/warn → red badge."""
    ag_reg.set_selected("hermes")
    ag_reg.set_enabled("hermes", True)  # force-enable; env never set
    r = client.get("/agents")
    assert ">configured but unusable<" in _badge(r.text)
    start = r.text.index('data-testid="agents-status-selected"')
    assert ">hermes<" in r.text[start:r.text.index("</strong>", start)]


# ---- probe reuse (not re-derived) -----------------------------------------


def test_card_uses_routing_probe_row(client, isolated_agent_state, monkeypatch):
    """The page's verdict comes from routing.probe_row — monkeypatching it
    must change the card, proving there is no parallel derivation."""
    sentinel = {"engine": "agents", "active_backend": "sentinel-agent",
                "kind": "network", "detail": "SENTINEL-DETAIL-42",
                "source": "env", "severity": "info"}
    monkeypatch.setattr(routing_mod, "probe_row",
                        lambda engine: dict(sentinel))
    r = client.get("/agents")
    assert "SENTINEL-DETAIL-42" in r.text
    assert "sentinel-agent" in r.text
    assert ">ready<" in _badge(r.text)


def test_card_verdict_matches_routing_board_row(client, isolated_agent_state,
                                                monkeypatch):
    """Equal output: the card's probe context is byte-equal to the agents
    row the Overview routing board renders."""
    monkeypatch.setenv(HERMES_URL_ENV, "http://hermes.example")
    board_row = next(r for r in routing_mod.build_routing_board()
                     if r["engine"] == "agents")
    assert routing_mod.probe_row("agents") == board_row
    page = client.get("/agents").text
    assert board_row["detail"] in page


def test_probe_row_unknown_engine_degrades(client):
    row = routing_mod.probe_row("no-such-engine")
    assert row["kind"] == "unknown"
    assert row["severity"] == "warn"


# ---- env block demoted, not removed ----------------------------------------


def test_env_details_block_still_present(client, isolated_agent_state):
    r = client.get("/agents")
    assert 'data-testid="agents-env-details"' in r.text
    assert "<details" in r.text
    assert "HERMES_URL" in r.text
    assert "(unset)" in r.text

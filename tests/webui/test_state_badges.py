"""M108 — unified feature-state badge vocabulary across status surfaces.

Before M108 every status surface rendered on/off/working its own way: the M61
routing board had grey/green/red severity inline-styles, Backends used
``badge--selected``/``badge--available``, Voice/Vision said "available"/
"configured", Integrations and Agents each had their own. M108 introduces ONE
badge set — the ``state_badge`` macro (templates/_macros.html) + the
``.badge--active/--idle/--error/--off/--unconfigured`` CSS classes — and
re-skins each surface onto it.

The contract this module pins:

  * the macro emits a single, predictable element shape (class + data-state +
    preserved testid) for each of the five states, and clamps anything off the
    vocabulary to 'unconfigured';
  * the five CSS classes exist and are visually distinct in style.css;
  * each surface MAPS its own already-computed state onto the right one of the
    five — it does NOT re-derive state. We drive each surface to a known state
    and assert the rendered data-state, NOT the colour, so the mapping is the
    load-bearing assertion.

Every existing per-surface testid is preserved (asserted here and unchanged in
the surfaces' own suites: test_webui / test_routing_board /
test_voice_network_config / test_guard_vision_deeppass / test_settings_page /
test_integrations / test_agents_status_card).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.agents import registry as ag_reg
from reachy_subconscious_expression_app.agents.hermes import HERMES_URL_ENV
from reachy_subconscious_expression_app.integrations import mcp_registry as mcp_registry_mod
from reachy_subconscious_expression_app.webui import server

STATES = ("active", "idle", "error", "off", "unconfigured")
STYLE_CSS = (
    Path(server.__file__).resolve().parent / "static" / "style.css"
)


@pytest.fixture
def client():
    return TestClient(server.app)


# --------------------------------------------------------------------------
# The macro: single source of truth
# --------------------------------------------------------------------------


def _render_badge(state: str, label: str, **kw) -> str:
    """Render the state_badge macro in isolation via the live Jinja env."""
    env = server.TEMPLATES.env
    macros = env.get_template("_macros.html").module
    return macros.state_badge(state, label, **kw).strip()


@pytest.mark.parametrize("state", STATES)
def test_macro_emits_unified_shape_per_state(state):
    """Every state renders one .badge with the shared marker class, the
    state-specific class, and a data-state attribute carrying that state."""
    html = _render_badge(state, "lbl")
    assert f'class="badge badge--state badge--{state}"' in html
    assert f'data-state="{state}"' in html
    assert ">lbl</span>" in html


def test_macro_preserves_testid_and_extra_attrs():
    html = _render_badge("active", "on", testid="my-testid",
                         attrs='x-show="available"')
    assert 'data-testid="my-testid"' in html
    assert 'x-show="available"' in html  # passed through for Alpine surfaces


def test_macro_clamps_unknown_state_to_unconfigured():
    """A typo / off-vocabulary state must degrade safely, never emit a bogus
    class — the badge stays neutral rather than blank/broken."""
    html = _render_badge("PANIC", "x")
    assert 'badge--unconfigured' in html
    assert 'data-state="unconfigured"' in html
    assert "badge--PANIC" not in html


# --------------------------------------------------------------------------
# The five CSS classes: present + distinct (light/dark safe)
# --------------------------------------------------------------------------


def test_five_badge_classes_defined_in_stylesheet():
    css = STYLE_CSS.read_text()
    for state in STATES:
        assert f".badge.badge--{state}" in css, state
    # the shared dot/flex base + its colour-blind-safe dot
    assert ".badge--state" in css
    assert ".badge--state::before" in css


def test_five_badge_classes_have_distinct_colours():
    """Each state must map to its own foreground colour so the five never
    collapse into one another — the milestone's 'visually distinct' clause.
    active=success, idle=warning, error=danger, off/unconfigured=muted but
    differentiated by background (tinted vs transparent)."""
    css = STYLE_CSS.read_text()

    def _block(selector: str) -> str:
        i = css.index(selector)
        return css[i:css.index("}", i)]

    assert "var(--ok)" in _block(".badge.badge--active")
    assert "var(--wip)" in _block(".badge.badge--idle")
    assert "var(--blocked)" in _block(".badge.badge--error")
    assert "var(--muted)" in _block(".badge.badge--off")
    assert "var(--muted)" in _block(".badge.badge--unconfigured")
    # off vs unconfigured share the muted hue but differ in background fill
    assert _block(".badge.badge--off") != _block(".badge.badge--unconfigured")
    assert "transparent" in _block(".badge.badge--unconfigured")


# --------------------------------------------------------------------------
# Per-surface mapping — each surface renders THROUGH the shared badge and
# maps its own computed state to the right one of the five.
# --------------------------------------------------------------------------


def _state_of(html: str, testid: str) -> str:
    """Pull the data-state of the badge carrying `testid`."""
    i = html.index(f'data-testid="{testid}"')
    span = html[html.rindex("<span", 0, i):html.index("</span>", i)]
    marker = 'data-state="'
    j = span.index(marker) + len(marker)
    return span[j:span.index('"', j)]


# ---- routing board (M61) — severity drives the state ---------------------


def test_routing_board_local_route_is_active(client):
    """A live local/network route → active (it is the running pick)."""
    r = client.get("/glance")
    assert r.status_code == 200
    # wakeword_stt is on-device by default in any env → kind 'local'
    assert _state_of(r.text, "routing-badge-wakeword_stt") == "active"


def test_routing_board_benign_unavailable_is_unconfigured(client, monkeypatch,
                                                          tmp_path):
    """unavailable + severity 'info' (unconfigured-by-choice) → unconfigured,
    NOT error. Isolate MCP state so no bridge is enabled (pre-write empty
    state so starter bootstrap does not enable home_assistant)."""
    import json
    state = tmp_path / "mcp_state.json"
    state.write_text(json.dumps({"version": 1, "servers": {}}))
    monkeypatch.setattr(mcp_registry_mod, "DEFAULT_STATE_FILE", state)
    r = client.get("/glance")
    assert _state_of(r.text, "routing-badge-mcp_bridges") == "unconfigured"


def test_routing_board_broken_config_is_error(client, monkeypatch, tmp_path):
    """unavailable + severity 'warn' (selected agent w/o HERMES_URL) → error."""
    monkeypatch.setattr(ag_reg, "DEFAULT_STATE_FILE", tmp_path / "agent.json")
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    assert ag_reg.set_selected("hermes")
    assert ag_reg.set_enabled("hermes", True)
    r = client.get("/glance")
    assert _state_of(r.text, "routing-badge-agents") == "error"


# ---- backends — selected vs available ------------------------------------


def test_backends_selected_is_active_others_idle(client, monkeypatch):
    monkeypatch.delenv("BACKEND_PROVIDER", raising=False)
    r = client.get("/backends")
    assert r.status_code == 200
    assert _state_of(r.text, "backend-status-huggingface") == "active"
    assert _state_of(r.text, "backend-status-openai") == "idle"


# ---- voice network-TTS (M93) — Alpine-reactive availability --------------


def test_voice_network_tts_badges_carry_active_and_unconfigured(client):
    """The available/unavailable pair maps to active/unconfigured. Both badges
    are present (Alpine toggles x-show); the testids are preserved."""
    r = client.get("/voice")
    assert r.status_code == 200
    assert _state_of(r.text, "network-tts-available") == "active"
    assert _state_of(r.text, "network-tts-unavailable") == "unconfigured"


# ---- settings vision-LLM (M99) — configured/enabled ----------------------


def test_settings_vision_llm_three_states_present(client):
    """The three Alpine-toggled badges map to active (configured+enabled),
    idle (configured, off) and unconfigured (not set up). Both configured
    states keep vision-llm-configured; unconfigured keeps its own testid."""
    r = client.get("/settings")
    assert r.status_code == 200
    html = r.text
    # active badge (configured && enabled)
    i = html.index('data-testid="vision-llm-configured"')
    active_span = html[html.rindex("<span", 0, i):html.index("</span>", i)]
    assert 'data-state="active"' in active_span
    assert 'x-show="configured && enabled"' in active_span
    # idle badge (configured && !enabled) — also vision-llm-configured
    j = html.index('data-testid="vision-llm-configured"', i + 1)
    idle_span = html[html.rindex("<span", 0, j):html.index("</span>", j)]
    assert 'data-state="idle"' in idle_span
    assert 'x-show="configured && !enabled"' in idle_span
    # unconfigured badge
    assert _state_of(html, "vision-llm-unconfigured") == "unconfigured"


# ---- integrations (M95) — registry severity -------------------------------


def test_integrations_unconfigured_maps_to_unconfigured(client):
    """Default isolated slack (autouse fixture) is not configured → the
    severity-driven badge maps to unconfigured."""
    r = client.get("/integrations")
    assert r.status_code == 200
    assert _state_of(r.text, "integration-badge-slack") == "unconfigured"


# ---- agents (M83) — probe verdict ----------------------------------------


def test_agents_no_agent_maps_to_unconfigured(client, monkeypatch, tmp_path):
    monkeypatch.setattr(ag_reg, "DEFAULT_STATE_FILE", tmp_path / "agent.json")
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    r = client.get("/agents")
    assert r.status_code == 200
    assert _state_of(r.text, "agents-status-badge") == "unconfigured"


def test_agents_configured_maps_to_active(client, monkeypatch, tmp_path):
    monkeypatch.setattr(ag_reg, "DEFAULT_STATE_FILE", tmp_path / "agent.json")
    monkeypatch.setenv(HERMES_URL_ENV, "http://hermes.example")
    r = client.get("/agents")
    assert _state_of(r.text, "agents-status-badge") == "active"


def test_agents_selected_unconfigured_maps_to_error(client, monkeypatch,
                                                    tmp_path):
    monkeypatch.setattr(ag_reg, "DEFAULT_STATE_FILE", tmp_path / "agent.json")
    monkeypatch.delenv(HERMES_URL_ENV, raising=False)
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    assert ag_reg.set_selected("hermes")
    assert ag_reg.set_enabled("hermes", True)
    r = client.get("/agents")
    assert _state_of(r.text, "agents-status-badge") == "error"

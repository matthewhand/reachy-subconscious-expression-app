"""M34 — Agent selection + enabled-state persistence.

UX rule per the user: setting env vars for an agent IMPLIES it's
configured + toggled on by default; the user can disable it from the
UI even if it's configured. Conversely, an unconfigured agent CAN
still be the selected backend (it just errors on submit) — useful for
proving the UI wiring before injecting the real env vars.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from . import Agent, NoAgent


log = logging.getLogger("agents.registry")

DEFAULT_STATE_FILE = (
    Path.home() / "reachy-subconscious-expression-app"
    / "external_profiles" / "subconscious_expression"
    / "agent_state.json"
)


def _all_agents() -> dict[str, Agent]:
    """Construct the full agent set. Order matters for default-selection:
    if 'hermes' is configured, it wins over 'none'."""
    from .hermes import HermesAgent
    return {
        "none": NoAgent(),
        "hermes": HermesAgent(),
    }


def list_agents() -> list[dict]:
    """For the WebUI: each agent's name + configured-state + enabled-state."""
    state = _read_state()
    rows = []
    for name, agent in _all_agents().items():
        configured = agent.is_configured()
        rows.append({
            "name": name,
            "configured": configured,
            # Effective enabled: explicit override wins; default = configured.
            "enabled": state.get("enabled", {}).get(name, configured),
            "selected": state.get("selected") == name,
        })
    return rows


def selected_agent() -> Agent:
    """Return the currently-selected agent. Selection rule:
      1. explicit `selected` in state file
      2. else: first agent that is_configured AND default-enabled
      3. else: 'none'
    """
    agents = _all_agents()
    state = _read_state()
    if state.get("selected") in agents:
        agent = agents[state["selected"]]
        if is_enabled(state["selected"]):
            return agent
    # Auto-pick: hermes wins over none if configured
    for name in ("hermes", "none"):
        if agents[name].is_configured() and is_enabled(name):
            return agents[name]
    return agents["none"]


def is_enabled(name: str) -> bool:
    """Per-agent enabled state. Default: True if configured, else False
    (so an unconfigured agent doesn't auto-enable)."""
    state = _read_state()
    explicit = state.get("enabled", {})
    if name in explicit:
        return bool(explicit[name])
    agent = _all_agents().get(name)
    return bool(agent and agent.is_configured())


def set_enabled(name: str, value: bool, state_path: Path | None = None) -> bool:
    if name not in _all_agents():
        return False
    state = _read_state(state_path)
    state.setdefault("enabled", {})[name] = bool(value)
    _write_state(state, state_path)
    log.info("agent %s enabled=%s", name, value)
    return True


def set_selected(name: str, state_path: Path | None = None) -> bool:
    if name not in _all_agents():
        return False
    state = _read_state(state_path)
    state["selected"] = name
    _write_state(state, state_path)
    log.info("selected agent: %s", name)
    return True


def _read_state(state_path: Path | None = None) -> dict:
    p = state_path or DEFAULT_STATE_FILE
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text()) or {}
    except Exception:
        log.warning("agent state unreadable; using empty")
        return {}


def _write_state(state: dict, state_path: Path | None = None) -> None:
    p = state_path or DEFAULT_STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2))

"""M34 — Agent selection + enabled-state persistence (Multi-Hermes support).

UX rule: setting env vars for an agent IMPLIES it is configured + toggled
on by default; the user can disable or pick any agent from the UI.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from . import Agent, NoAgent


log = logging.getLogger("agents.registry")

DEFAULT_STATE_FILE = (
    Path.home() / "reachy-subconscious-expression-app"
    / "external_profiles" / "subconscious_expression"
    / "agent_state.json"
)


def _all_agents() -> dict[str, Agent]:
    """Construct the full agent set."""
    from .hermes import HermesAgent
    return {
        "none": NoAgent(),
        "hermes": HermesAgent(
            name="hermes",
            url_env="HERMES_URL",
            key_env="HERMES_API_KEY",
            description="Default Hermes agent (points to primary Hermes instance).",
        ),
        "hermes_core": HermesAgent(
            name="hermes_core",
            url_env="HERMES_CORE_URL",
            key_env="HERMES_CORE_API_KEY",
            description="Primary Hermes Core (HERMES_CORE_URL) with 10 MCP tools (OpenSwarm, Home Assistant, Notion, Asana, WordPress, VirusTotal, WolframAlpha, Brave search, Kanban, Notes).",
        ),
        "hermes_secondary": HermesAgent(
            name="hermes_secondary",
            url_env="HERMES_SECONDARY_URL",
            key_env="HERMES_SECONDARY_API_KEY",
            description="Secondary Hermes (HERMES_SECONDARY_URL) for auxiliary processing, DevOps, and second opinions.",
        ),
    }


def list_agents() -> list[dict]:
    """For the WebUI: each agent's name + description + configured-state + enabled-state."""
    state = _read_state()
    rows = []
    for name, agent in _all_agents().items():
        configured = agent.is_configured()
        desc = getattr(agent, "description", "")
        if not desc:
            if name == "none":
                desc = "null backend — submit() always errors. Use to disable agents entirely."
            elif name == "hermes":
                desc = "Default Hermes agent alias (POST /v1/runs)."
        rows.append({
            "name": name,
            "description": desc,
            "configured": configured,
            # Effective enabled: explicit override wins; default = configured.
            "enabled": state.get("enabled", {}).get(name, configured),
            "selected": state.get("selected") == name,
        })
    return rows


def selected_agent() -> Agent:
    """Return the currently-selected agent. Selection rule:
      1. explicit `selected` in state file IF the user hasn't disabled it
      2. else: first agent that is_configured AND default-enabled
      3. else: 'none'
    """
    agents = _all_agents()
    state = _read_state()
    selected_name = state.get("selected")
    if selected_name in agents and is_enabled(selected_name):
        return agents[selected_name]
    if selected_name and not is_enabled(selected_name):
        log.info("selected agent %r is disabled; falling back to auto-pick",
                 selected_name)
    # Auto-pick priority: hermes -> hermes_core -> hermes_secondary -> none
    for name in ("hermes", "hermes_core", "hermes_secondary", "none"):
        if name in agents and agents[name].is_configured() and is_enabled(name):
            return agents[name]
    return agents["none"]


def is_enabled(name: str) -> bool:
    """Per-agent enabled state."""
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
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(json.dumps(state, indent=2))
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)

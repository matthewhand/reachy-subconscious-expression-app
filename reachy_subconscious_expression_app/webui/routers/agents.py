"""Background-agents admin routes (/agents*).

Pluggable multi-agent backend management and live execution dashboard.
Exposes hermes_core (10.0.0.30), hermes_secondary (10.0.0.36), and legacy aliases.
"""

from __future__ import annotations

import logging
import os
import time
from fastapi import Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

log = logging.getLogger(__name__)


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _ADMIN = S._ADMIN
    _ERR_400 = S._ERR_400

    @app.get("/agents", response_class=HTMLResponse, tags=["webui"],
             dependencies=_ADMIN)
    async def agents_tab(request: Request) -> HTMLResponse:
        """Pluggable background AI agents management tab."""
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        from reachy_subconscious_expression_app.agents.hermes import (
            HERMES_URL_ENV, HERMES_KEY_ENV,
            HERMES_CORE_URL_ENV, HERMES_CORE_KEY_ENV,
            HERMES_SECONDARY_URL_ENV, HERMES_SECONDARY_KEY_ENV,
            hermes_url,
        )
        from . import routing as routing_mod
        from reachy_subconscious_expression_app.core.credentials import DEFAULT_ENV_FILE

        agents_rows = ag_reg.list_agents()
        probe = routing_mod.probe_row("agents")
        selected_name = probe.get("active_backend", "none")
        selected_row = next(
            (a for a in agents_rows if a["name"] == selected_name), None)

        return _render(
            request, "agents",
            agents=agents_rows,
            probe=probe,
            selected_row=selected_row,
            hermes_url=os.environ.get(HERMES_URL_ENV, ""),
            hermes_key_present=bool(os.environ.get(HERMES_KEY_ENV)),
            hermes_core_url=os.environ.get(HERMES_CORE_URL_ENV, ""),
            hermes_core_key_present=bool(os.environ.get(HERMES_CORE_KEY_ENV)),
            hermes_secondary_url=os.environ.get(HERMES_SECONDARY_URL_ENV, ""),
            hermes_secondary_key_present=bool(os.environ.get(HERMES_SECONDARY_KEY_ENV)),
            url_env=HERMES_URL_ENV,
            key_env=HERMES_KEY_ENV,
            core_url_env=HERMES_CORE_URL_ENV,
            core_key_env=HERMES_CORE_KEY_ENV,
            sec_url_env=HERMES_SECONDARY_URL_ENV,
            sec_key_env=HERMES_SECONDARY_KEY_ENV,
            env_file=str(DEFAULT_ENV_FILE),
        )

    @app.post("/agents/select", tags=["admin"], dependencies=_ADMIN)
    async def agents_select(name: str = Form(...)) -> JSONResponse:
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        ok = ag_reg.set_selected(name)
        return JSONResponse({"ok": ok, "name": name})

    @app.post("/agents/enabled", tags=["admin"], dependencies=_ADMIN)
    async def agents_enabled(name: str = Form(...), enabled: str = Form(...)) -> JSONResponse:
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        want = enabled.lower() in ("1", "true", "on", "yes")
        ok = ag_reg.set_enabled(name, want)
        return JSONResponse({"ok": ok, "name": name, "enabled": want})

    @app.post("/agents/submit", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def agents_submit(input: str = Form(...),
                            session_id: str = Form(""),
                            agent_name: str = Form("")) -> JSONResponse:
        """Fire a one-shot agent run against a target or currently-selected agent."""
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        if agent_name:
            agent = ag_reg.get_agent(agent_name) or ag_reg.selected_agent()
        else:
            agent = ag_reg.selected_agent()

        try:
            handle = await agent.submit(input=input,
                                        session_id=session_id or None)
        except Exception as e:
            return JSONResponse(
                {"ok": False, "agent": agent.name, "error": str(e)},
                status_code=400,
            )

        try:
            from reachy_subconscious_expression_app.agents.pending_runs import append
            append(handle.run_id, (input or "")[:120])
            from reachy_subconscious_expression_app.agents.tracker import track_start
            track_start(handle.run_id, agent.name, input, mode="async")
        except Exception as _e:
            log.warning("agents/submit: pending_runs.append failed: %s", _e)

        return JSONResponse({
            "ok": True,
            "agent": agent.name,
            "run_id": handle.run_id,
            "initial_status": handle.initial_status,
            "submitted_at": handle.submitted_at,
        })

    @app.post("/agents/run_sync", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def agents_run_sync(input: str = Form(...),
                              agent_name: str = Form("")) -> JSONResponse:
        """Directly execute a prompt against an agent and await the completed response."""
        from reachy_subconscious_expression_app.conscious.conv_agent_tool import (
            _create_agent_runner, _core_agent_runner, _secondary_agent_runner, _default_agent_runner
        )
        from reachy_subconscious_expression_app.agents import registry as ag_reg

        t0 = time.time()
        target = agent_name.strip()
        if target == "hermes_core":
            res = await _core_agent_runner(input)
        elif target == "hermes_secondary":
            res = await _secondary_agent_runner(input)
        elif target:
            runner = _create_agent_runner(target)
            res = await runner(input)
        else:
            res = await _default_agent_runner(input)

        elapsed = round(time.time() - t0, 2)
        return JSONResponse({
            "ok": True,
            "target": target or ag_reg.selected_agent().name,
            "elapsed_seconds": elapsed,
            "result": res,
        })

    @app.get("/agents/live", tags=["admin"], dependencies=_ADMIN)
    async def agents_live() -> JSONResponse:
        """Return live snapshot of active and running background agents."""
        return JSONResponse({"ok": True, "agents": S._state_agents()})

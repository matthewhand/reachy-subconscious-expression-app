"""Background-agents admin routes (``/agents*``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). ADMIN-tier: the tab exposes the hermes URL + key-present
flag and offers select/submit which can drive arbitrary tool calls through
the LLM.

Handler bodies are byte-identical; shared primitives are captured from the
live ``server`` module inside ``register(app)`` (see
``routers/mcp_bridges.py``).
"""

from __future__ import annotations

# `Request` at module scope (not a register()-local): FastAPI resolves the
# `request: Request` handler annotation via the handler's __globals__ — see
# routers/config_tabs.py for the full rationale.
from fastapi import Form, Request
from fastapi.responses import HTMLResponse, JSONResponse


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _ADMIN = S._ADMIN
    _ERR_400 = S._ERR_400

    # Agents tab is ADMIN — it exposes hermes URL + key-present flag and
    # offers /agents/select + /agents/submit which can drive arbitrary tool
    # calls through the LLM.
    @app.get("/agents", response_class=HTMLResponse, tags=["webui"],
             dependencies=_ADMIN)
    async def agents_tab(request: Request) -> HTMLResponse:
        """M34 — pluggable background AI agents (none / hermes)."""
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        from reachy_subconscious_expression_app.agents.hermes import (
            HERMES_URL_ENV, HERMES_KEY_ENV, hermes_url,
        )
        import os as _os
        # UX pass 2 — lead with an answer, not an env dump: the status card
        # REUSES the routing board's agents probe (routing.probe_row) so the
        # verdict here can never drift from the Overview routing board.
        from . import routing as routing_mod
        agents_rows = ag_reg.list_agents()
        probe = routing_mod.probe_row("agents")
        selected_name = probe.get("active_backend", "none")
        selected_row = next(
            (a for a in agents_rows if a["name"] == selected_name), None)
        from reachy_subconscious_expression_app.core.credentials import DEFAULT_ENV_FILE
        return _render(
            request, "agents",
            agents=agents_rows,
            probe=probe,
            selected_row=selected_row,
            hermes_url=hermes_url() or "",
            hermes_key_present=bool(_os.environ.get(HERMES_KEY_ENV)),
            url_env=HERMES_URL_ENV,
            key_env=HERMES_KEY_ENV,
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
                             session_id: str = Form("")) -> JSONResponse:
        """M34 — fire a one-shot agent run against the currently-selected agent.
        Returns the run handle immediately; doesn't drive to completion (the
        completion handler is meant to run in the subconscious thread)."""
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        agent = ag_reg.selected_agent()
        try:
            handle = await agent.submit(input=input,
                                         session_id=session_id or None)
        except Exception as e:
            return JSONResponse(
                {"ok": False, "agent": agent.name, "error": str(e)},
                status_code=400,
            )
        # Register in pending_runs so the guardian watcher delivers the
        # result as a spoken notification (same path as the conv tool).
        try:
            from reachy_subconscious_expression_app.agents.pending_runs import append
            append(handle.run_id, (input or "")[:120])
        except Exception as _e:
            log.warning("agents/submit: pending_runs.append failed: %s", _e)

        return JSONResponse({
            "ok": True,
            "agent": agent.name,
            "run_id": handle.run_id,
            "initial_status": handle.initial_status,
            "submitted_at": handle.submitted_at,
        })

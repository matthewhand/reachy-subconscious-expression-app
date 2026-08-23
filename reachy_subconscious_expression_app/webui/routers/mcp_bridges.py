"""MCP-bridges admin routes (``/mcp_bridges*``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). The whole family is ADMIN-tier: viewing the tab is the
first step in registering a command= shell-exec bridge, so even the GET is
gated.

The handler bodies are byte-identical to the originals; they live inside
``register(app)`` so the shared primitives they used as module globals in
server.py (``_render``, ``_ADMIN``, ``_ERR_400``/``_ERR_404``,
``ErrorResponse``) are captured from the fully-initialised ``server``
module at registration time. ``register(app)`` is called from the bottom of
``server.py`` AFTER every such name exists, so the function-local
``from .. import server`` resolves the live, complete module (the same
call-time-resolution discipline M52 used for the notifications package).
"""

from __future__ import annotations

# `Request` is imported at module scope (not a register()-local) because
# FastAPI resolves the `request: Request` handler annotation via the handler's
# __globals__ — see routers/config_tabs.py for the full rationale.
from fastapi import Form, Request
from fastapi.responses import HTMLResponse, JSONResponse


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _ADMIN = S._ADMIN
    _ERR_400 = S._ERR_400
    _ERR_404 = S._ERR_404
    ErrorResponse = S.ErrorResponse

    # Render the bridges tab as admin — viewing it is the first step in
    # registering a command=/bin/sh shell-exec bridge (the unauth-RCE vector
    # critic 4 flagged). Whole /mcp_bridges family is admin.
    @app.get("/mcp_bridges", response_class=HTMLResponse, tags=["webui"],
             dependencies=_ADMIN)
    async def mcp_bridges(request: Request) -> HTMLResponse:
        import json as _json
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        reg = MCPRegistry()
        base = reg.read_base_config()
        aggregate = reg.aggregate_with_base()
        from reachy_subconscious_expression_app.core.credentials import DEFAULT_ENV_FILE
        return _render(
            request, "mcp_bridges",
            servers=reg.list_all(),
            aggregated_prompt=reg.aggregated_prompt_addendum(),
            base_json=_json.dumps(base, indent=2) if base else "",
            base_config=base or {},
            aggregate_json=_json.dumps(aggregate, indent=2),
            aggregate_config=aggregate or {},
            aggregate_count=len(aggregate.get("mcpServers", {})),
            env_file=str(DEFAULT_ENV_FILE),
        )

    @app.post("/mcp_bridges/toggle", tags=["admin"], dependencies=_ADMIN)
    async def mcp_bridges_toggle(server_id: str = Form(...),
                                 enabled: str = Form(...)) -> JSONResponse:
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        reg = MCPRegistry()
        want = enabled.lower() in ("1", "true", "on", "yes")
        ok = reg.enable(server_id) if want else reg.disable(server_id)
        return JSONResponse({"ok": ok, "server_id": server_id, "enabled": want})

    @app.post("/mcp_bridges/prompt_fragment", tags=["admin"], dependencies=_ADMIN)
    async def mcp_bridges_prompt_fragment(server_id: str = Form(...),
                                           text: str = Form("")) -> JSONResponse:
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        reg = MCPRegistry()
        ok = reg.set_prompt_fragment(server_id, text)
        return JSONResponse({"ok": ok, "server_id": server_id, "bytes": len(text)})

    @app.post("/mcp_bridges/tool_filter", tags=["admin"], dependencies=_ADMIN)
    async def mcp_bridges_tool_filter(
        server_id: str = Form(...),
        mode: str = Form("none"),
        tools: str = Form(""),
    ) -> JSONResponse:
        """M29.3 — set per-tool whitelist/blacklist. `tools` is comma-separated."""
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        names = [t.strip() for t in tools.split(",") if t.strip()]
        reg = MCPRegistry()
        ok = reg.set_tool_filter(server_id, mode, names)
        return JSONResponse({"ok": ok, "server_id": server_id, "mode": mode, "count": len(names)})

    @app.post("/mcp_bridges/add_custom", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def mcp_bridges_add_custom(
        server_id: str = Form(...),
        display_name: str = Form(""),
        description: str = Form(""),
        command: str = Form("uvx"),
        args: str = Form(""),
        env_json: str = Form("{}"),
        prompt_fragment: str = Form(""),
    ) -> JSONResponse:
        """M29.4 — register a user-supplied MCP server. `args` is comma-separated;
        `env_json` is a JSON object of `{"KEY": "value" or "${VAR}"}` pairs."""
        import json as _json
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry, MCPServerConfig
        try:
            env_dict = _json.loads(env_json) if env_json.strip() else {}
            if not isinstance(env_dict, dict):
                raise ValueError("env_json must decode to an object")
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"env_json invalid: {e}"}, status_code=400)
        cfg = MCPServerConfig(
            id=server_id,
            display_name=display_name or server_id,
            description=description,
            command=command,
            args=[a.strip() for a in args.split(",") if a.strip()],
            env={str(k): str(v) for k, v in env_dict.items()},
            source="custom",
            prompt_fragment=prompt_fragment,
            default_prompt_fragment=description,
        )
        reg = MCPRegistry()
        try:
            ok = reg.add_custom(cfg)
        except ValueError as e:
            # M49.7 — command allowlist rejection.
            return JSONResponse(
                {"ok": False, "error": str(e),
                 "hint": "Set REACHY_MCP_COMMAND_ALLOWLIST to extend"},
                status_code=400,
            )
        return JSONResponse({"ok": ok, "server_id": server_id})

    @app.post("/mcp_bridges/remove", tags=["admin"], dependencies=_ADMIN)
    async def mcp_bridges_remove(server_id: str = Form(...)) -> JSONResponse:
        """M29.4 — remove a custom server (preloaded servers cannot be removed)."""
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        reg = MCPRegistry()
        ok = reg.remove(server_id)
        return JSONResponse({"ok": ok, "server_id": server_id})

    @app.get("/mcp_bridges/base", tags=["admin"], dependencies=_ADMIN)
    async def mcp_bridges_get_base() -> JSONResponse:
        """M29.6 — return the user's base mcpServers JSON + the live aggregate.

        API-only; not consumed by the tab.
        """
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        reg = MCPRegistry()
        return JSONResponse({
            "base": reg.read_base_config(),
            "aggregate": reg.aggregate_with_base(),
        })

    @app.post("/mcp_bridges/base", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def mcp_bridges_set_base(payload: str = Form(...)) -> JSONResponse:
        """M29.6 — accept a Claude-Desktop-shaped mcpServers JSON (or a bare
        `{id: {...}}` dict) as the launch base."""
        import json as _json
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        try:
            data = _json.loads(payload)
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"invalid JSON: {e}"}, status_code=400)
        reg = MCPRegistry()
        try:
            wrote = reg.write_base_config(data)
        except ValueError as e:
            # M49.7 — command allowlist rejection (all-or-nothing).
            return JSONResponse(
                {"ok": False, "error": str(e),
                 "hint": "Set REACHY_MCP_COMMAND_ALLOWLIST to extend"},
                status_code=400,
            )
        if not wrote:
            return JSONResponse(
                {"ok": False, "error": "shape must be {mcpServers: {id: {command, ...}}} or {id: {...}}"},
                status_code=400,
            )
        return JSONResponse({
            "ok": True,
            "aggregate_count": len(reg.aggregate_with_base().get("mcpServers", {})),
        })

    @app.post("/mcp_bridges/base/clear", tags=["admin"], dependencies=_ADMIN)
    async def mcp_bridges_clear_base() -> JSONResponse:
        """M29.6 — remove the user-supplied base config."""
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
        cleared = MCPRegistry().clear_base_config()
        return JSONResponse({"ok": True, "cleared": cleared})

    @app.post("/mcp_bridges/test", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400, 404: _ERR_404,
                         502: {"model": ErrorResponse, "description": "Bridge launch failed."},
                         504: {"model": ErrorResponse, "description": "Bridge probe timed out."}})
    async def mcp_bridges_test(server_id: str = Form(...)) -> JSONResponse:
        """M29.4 — bring a bridge up briefly, list its tools, tear it down.

        Returns {ok, tool_count, tool_names, error} so the UI can render
        a per-server "Test" verdict. Times out at 30 s.
        """
        import asyncio as _aio
        from contextlib import AsyncExitStack
        from reachy_subconscious_expression_app.llm.llm_harness import (
            resolve_bridge_launch, _apply_tool_filter,
        )
        from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry

        reg = MCPRegistry()
        server = reg.get(server_id)
        if server is None:
            return JSONResponse({"ok": False, "error": f"unknown server {server_id!r}"}, status_code=404)
        try:
            cfg = resolve_bridge_launch(server_id, registry=reg)
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"resolve failed: {e}"}, status_code=400)

        async def _probe():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            import os as _os
            async with AsyncExitStack() as stack:
                params = StdioServerParameters(
                    command=cfg.command, args=cfg.args,
                    env={**_os.environ, **cfg.env},
                )
                read, write = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                listing = await session.list_tools()
                filtered = _apply_tool_filter(listing.tools, server)
                return {
                    "ok": True,
                    "tool_count_discovered": len(listing.tools),
                    "tool_count_after_filter": len(filtered),
                    "tool_names": [t.name for t in filtered],
                }

        try:
            result = await _aio.wait_for(_probe(), timeout=30.0)
        except _aio.TimeoutError:
            return JSONResponse({"ok": False, "error": "bridge probe timed out after 30s"}, status_code=504)
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"bridge launch failed: {e}"}, status_code=502)
        return JSONResponse(result)

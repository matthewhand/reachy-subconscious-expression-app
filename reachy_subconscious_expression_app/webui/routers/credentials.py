"""Credentials admin routes (``/credentials*``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). ADMIN-tier: even rendering the page exposes which env-var
keys are configured, and ``/credentials/set`` is the highest-risk write
surface in the app.

Handler bodies are byte-identical; shared primitives (``_render``,
``_ADMIN``, ``_ERR_400``) are captured from the live ``server`` module
inside ``register(app)`` — see ``routers/mcp_bridges.py`` for the rationale.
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

    # Credentials tab is ADMIN — even a read of the page exposes which env-var
    # keys are configured; coupled with `/credentials/set` it forms the
    # credential-management surface that critic 4 flagged as highest-risk.
    @app.get("/credentials", response_class=HTMLResponse, tags=["webui"],
             dependencies=_ADMIN)
    async def credentials_tab(request: Request) -> HTMLResponse:
        """M16 — manage env-var credentials (known + custom).

        Strictly write-only by policy: the server never sends stored values
        back to the browser. The UI shows whether a key is set + its length
        only. Operators rotate by writing a new value (overwrite) or by
        clearing the row.
        """
        from reachy_subconscious_expression_app.core.credentials import (
            list_credentials, list_custom_credentials, DEFAULT_ENV_FILE,
        )
        # UX pass 2 — scanability: counts feed the page-top summary chip
        # ("N of M configured"). Pure presentation over facts the template
        # already had (each row's `set` flag); no secret values involved.
        known = list_credentials()
        custom = list_custom_credentials()
        return _render(
            request, "credentials",
            credentials=known,
            custom_credentials=custom,
            set_count=sum(1 for c in known if c.set),
            total_count=len(known),
            env_path=str(DEFAULT_ENV_FILE),
        )

    @app.post("/credentials/set", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def credentials_set(key: str = Form(...), value: str = Form(...)) -> JSONResponse:
        """M16 — write a credential into the .env file.

        Accepts any key that passes :func:`is_safe_key` (regex shape +
        blocklist of process-execution hijack vectors like PATH/LD_PRELOAD).
        Known keys get rich UI; custom keys land in the 'custom' section.
        """
        from reachy_subconscious_expression_app.core.credentials import is_safe_key, write_env_file
        if not is_safe_key(key):
            return JSONResponse(
                {"ok": False, "error": f"unsafe credential key {key!r}",
                 "hint": "Keys must match ^[A-Z_][A-Z0-9_]*$ and not be in the "
                         "blocklist (PATH/LD_PRELOAD/HOME/etc.)."},
                status_code=400,
            )
        try:
            changed = write_env_file({key: value})
        except ValueError as e:
            return JSONResponse(
                {"ok": False, "error": str(e),
                 "hint": "Strip newlines from the value or use a different secret."},
                status_code=400,
            )
        return JSONResponse({
            "ok": True, "key": key, "changed": changed,
            "note": "Restart the WebUI / conv-app to pick up the new value (process reads env at startup).",
        })

    @app.post("/credentials/clear", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def credentials_clear(key: str = Form(...)) -> JSONResponse:
        """M16 — remove a key from the .env file. Same safe-key gate as set."""
        from reachy_subconscious_expression_app.core.credentials import is_safe_key, write_env_file
        if not is_safe_key(key):
            return JSONResponse(
                {"ok": False, "error": f"unsafe credential key {key!r}"},
                status_code=400,
            )
        changed = write_env_file({key: None})
        return JSONResponse({"ok": True, "key": key, "removed": changed > 0})

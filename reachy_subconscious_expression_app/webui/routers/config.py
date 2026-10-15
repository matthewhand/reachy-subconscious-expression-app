"""Unified settings API — generic CRUD over the settings registry.

One pair of routes (`GET /config`, `GET`/`PUT /config/{key}`) serves *every*
entry in ``webui.settings_registry`` with one uniform envelope, instead of a
bespoke endpoint per toggle. A new operator setting is a single registry entry;
it gets this API (and the registry-driven Settings page) for free.

PUT is FAMILY-tier (all current settings are family; the registry carries a
per-setting ``tier`` for when an admin-only setting is added). Reads are open,
matching the other live/state GETs.
"""

from __future__ import annotations

from fastapi import Body
from fastapi.responses import JSONResponse

from .. import settings_registry as reg


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    ErrorResponse = S.ErrorResponse

    @app.get("/config", tags=["state"], dependencies=_FAMILY)  # issue #56 (C3)
    async def get_config() -> dict:
        """Every operator-tunable setting: its spec + current value."""
        return {"settings": reg.snapshot()}

    @app.get("/config/{key}", tags=["state"],
             responses={404: {"model": ErrorResponse, "description": "Unknown setting."}})
    async def get_config_key(key: str) -> JSONResponse:
        """One setting's current value."""
        s = reg.by_key(key)
        if s is None:
            return JSONResponse({"ok": False, "error": "unknown setting"}, status_code=404)
        return JSONResponse({"ok": True, "key": key, "value": s.view()["value"]})

    @app.put("/config/{key}", tags=["control"], dependencies=_FAMILY,
             responses={400: {"model": ErrorResponse, "description": "Invalid value."},
                        404: {"model": ErrorResponse, "description": "Unknown setting."}})
    async def put_config_key(key: str, body: dict = Body(...)) -> JSONResponse:
        """Set a setting's value (validated by the registry). Returns the
        stored value back so the client can reconcile."""
        s = reg.by_key(key)
        if s is None:
            return JSONResponse({"ok": False, "error": "unknown setting"}, status_code=404)
        ok, err = s.put(body if isinstance(body, dict) else {})
        if not ok:
            return JSONResponse({"ok": False, "error": err or "invalid value"}, status_code=400)
        return JSONResponse({"ok": True, "key": key, "value": s.view()["value"]})

    @app.delete("/config/{key}", tags=["control"], dependencies=_FAMILY,
                responses={400: {"model": ErrorResponse,
                                 "description": "Setting has no default to reset to."},
                           404: {"model": ErrorResponse, "description": "Unknown setting."}})
    async def delete_config_key(key: str) -> JSONResponse:
        """Reset a resettable setting to its baked-in default (deletes the
        override file). Returns the post-reset value; ``cleared`` says
        whether an override actually existed."""
        s = reg.by_key(key)
        if s is None:
            return JSONResponse({"ok": False, "error": "unknown setting"}, status_code=404)
        if s.clear is None:
            return JSONResponse({"ok": False, "error": "setting is not resettable"},
                                status_code=400)
        cleared = s.clear()
        return JSONResponse({"ok": True, "key": key, "cleared": cleared,
                             "value": s.view()["value"]})

"""Voice profiles API endpoints (issue #181).

Four endpoints:
  GET /voice_profiles                    — resolved profiles per default/mode/wake
  GET /voice_profiles/options            — selectable ids per field
  PUT /voice_profiles/{level}/{id}        — validate, scope-guard, persist
  DELETE /voice_profiles/{level}/{id}[?field=...]  — reset

All responses use the family tier; writes require bearer token.
"""

from __future__ import annotations

from typing import Any

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from ...core import voice_profile as vp_mod
from ...wakewords import mode_map
from ...wakewords.mode_map import MODES
from ..auth import require_tier


def register(app) -> None:
    from .. import server as S  # noqa: F811 — re-bind after import

    _FAMILY = S._FAMILY
    ErrorResponse = S.ErrorResponse

    # ---- 1. GET /voice_profiles ----
    @app.get("/voice_profiles", tags=["state"], dependencies=_FAMILY)
    async def voice_profiles(request: Request) -> JSONResponse:
        """Resolved voice profiles: default, each mode, each wake word.

        Returns per-field source (saved/env/default), egress badge, health
        dot and worst_egress badge, plus a missing field list if any profile
        option was dropped on the floor.
        """
        pro = vp_mod.all_profiles()
        payload: dict[str, dict[str, Any]] = {}
        for key, resolved in pro.items():
            payload[key] = {
                "profile": resolved.profile.to_dict(),
                "sources": resolved.sources,
                "egress": resolved.egress,
                "health": resolved.health,
                "worst_egress": resolved.worst_egress,
                "persona_name": resolved.persona_name,
            }
            if resolved.missing:
                payload[key]["missing"] = resolved.missing
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    # ---- 2. GET /voice_profiles/options ----
    @app.get("/voice_profiles/options", tags=["state"], dependencies=_FAMILY)
    async def voice_profiles_options(request: Request) -> JSONResponse:
        """Selectable ids per profile field, with label, egress, health
        and allowed-under-current-scope flag."""
        opts = vp_mod.get_options()
        return JSONResponse({"options": {f: [o.to_dict() for o in opts[f]] for f in opts}})

    # ---- 3. PUT /voice_profiles/{level}/{id} ----
    @app.put("/voice_profiles/{level}/{id}", tags=["control"],
             dependencies=_FAMILY,
             responses={400: {"model": ErrorResponse, "description": "Unknown level or id"},
                        409: {"model": ErrorResponse,
                              "description": "Scope refusal — choice disallowed under current processing scope"},
                        401: {"model": ErrorResponse, "description": "Missing or invalid bearer token"},
                        403: {"model": ErrorResponse,
                              "description": "Insufficient tier for this operation"}})
    async def put_voice_profile(
        level: str,
        id: str,
        request: Request,
        body: dict[str, Any] = Body(...),
    ) -> JSONResponse:
        """Validate, scope-guard, then persist a profile.

        Body keys are profile field names (pipeline, stt, llm, llm_fallback, tts, diarizer, persona)
        with option ids as values.
        """
        await require_tier("family")(request)

        # Validate level
        if level == "default":
            target_key = None
        elif level == "mode":
            if id not in MODES:
                return JSONResponse({"ok": False,
                    "error": f"Unknown mode: {id}"}, status_code=400)
            target_key = ("mode", id)
        elif level == "wake":
            if not mode_map.is_known_wake_model(id):
                return JSONResponse({"ok": False,
                    "error": f"Unknown wake word: {id}"}, status_code=400)
            target_key = ("wake", id)
        else:
            return JSONResponse({"ok": False,
                "error": f"Unknown level: {level}"}, status_code=400)

        # Build VoiceProfile from body
        fields: dict[str, str] = {}
        for name in vp_mod.PROFILE_FIELDS:
            if name in body:
                val = str(body[name])
                if val:
                    fields[name] = val

        profile = vp_mod.VoiceProfile(**fields)
        try:
            vp_mod.validate_profile(profile)
        except ValueError as exc:
            return JSONResponse({"ok": False,
                "error": str(exc)}, status_code=400)
        except vp_mod.ScopeRefusal as exc:
            return JSONResponse({"ok": False,
                "error": str(exc)}, status_code=409)

        # Use empty string for default ident
        save_ident = "" if level == "default" else id
        vp_mod.save_profile(level, save_ident, profile)
        vp_mod.clear_options_cache()
        return JSONResponse({"ok": True})

    # ---- 4. DELETE /voice_profiles/{level}/{id}[?field=...] ----
    @app.delete("/voice_profiles/{level}/{id}", tags=["control"],
             dependencies=_FAMILY,
             responses={400: {"model": ErrorResponse,
                              "description": "Unknown level or id"},
                        404: {"model": ErrorResponse,
                              "description": "Profile or field not found"}})
    async def delete_voice_profile(
        level: str,
        id: str,
        request: Request,
        field: str | None = None,
    ) -> JSONResponse:
        """Reset a profile or a single field (revert to next resolution level)."""
        await require_tier("family")(request)

        if level == "default":
            target_key = None
        elif level == "mode":
            if id not in MODES:
                return JSONResponse({"ok": False,
                    "error": f"Unknown mode: {id}"}, status_code=400)
            target_key = ("mode", id)
        elif level == "wake":
            if not mode_map.is_known_wake_model(id):
                return JSONResponse({"ok": False,
                    "error": f"Unknown wake word: {id}"}, status_code=400)
            target_key = ("wake", id)
        else:
            return JSONResponse({"ok": False,
                "error": f"Unknown level: {level}"}, status_code=400)
        # Use empty string for default ident
        delete_ident = "" if level == "default" else id
        ok = vp_mod.delete_profile(level, delete_ident, field)
        vp_mod.clear_options_cache()
        return JSONResponse({"ok": ok})
"""OpenAI Realtime cost-guard controls (issue #71).

``GET /realtime/status`` returns the guard snapshot: enabled, armed, model,
caps, today's usage, and whether a key is present (never the key itself).
``POST /realtime/arm`` sets the one-shot arm, so the next ``hey mycroft``
opens ONE guarded session of at most 60 s. ``POST /realtime/disarm``
clears it.

The WebUI never talks to OpenAI. It only writes the arm file, which the
guardian process reads.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse


def _lock_state() -> tuple[bool, bool]:
    from ...behaviours import estop_latch, sleep_lock
    try:
        locked = bool(sleep_lock.is_locked())
    except Exception:
        locked = False
    try:
        estopped = bool(estop_latch.is_latched())
    except Exception:
        estopped = False
    return locked, estopped


def register(app) -> None:
    from .. import server as S
    from ...conversation import realtime_guard as rg

    _FAMILY = S._FAMILY
    log = S.log

    @app.get("/realtime/status", tags=["realtime"], dependencies=_FAMILY)
    async def realtime_status() -> JSONResponse:
        """Cost-guard snapshot. Contains no secrets."""
        return JSONResponse(rg.status())

    @app.post("/realtime/arm", tags=["realtime"], dependencies=_FAMILY)
    async def realtime_arm() -> JSONResponse:
        """Arm ONE OpenAI Realtime test (expires in 2 min). The next
        ``hey mycroft`` wake uses it. Refused (409) when the guard is
        disabled, the budget is spent, the key is missing, the robot is
        sleep-locked or e-stopped, or a session is already running."""
        locked, estopped = _lock_state()
        why = rg.can_arm(locked=locked, estopped=estopped)
        if why:
            return JSONResponse({"ok": False, "armed": False, "reason": why,
                                 "error": f"OpenAI test refused: {why}",
                                 "status": rg.status()}, status_code=409)
        rec = rg.arm(source="webui")
        log.warning("realtime test armed from the WebUI")
        return JSONResponse({"ok": True, "armed": True,
                             "expires_in_s": int(rg.ARM_TTL_S),
                             "say": "hey mycroft", "id": rec["id"],
                             "status": rg.status()})

    @app.post("/realtime/disarm", tags=["realtime"], dependencies=_FAMILY)
    async def realtime_disarm() -> JSONResponse:
        rg.disarm()
        return JSONResponse({"ok": True, "armed": False, "status": rg.status()})

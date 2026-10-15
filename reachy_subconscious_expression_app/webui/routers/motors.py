"""Motor locks API + legacy /motors redirect.

``GET /motors`` redirects to Operating Mode Puppet (motor direct-actions live
there). ``GET /motor_locks`` still serves the live per-group lock snapshot
computed server-side from guardian state + motor-state via
``motor_groups.py``.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse


def motor_locks_snapshot() -> dict:
    """Compute the live per-group lock snapshot. Best-effort: missing live
    state falls back to a safe 'sleep/disabled' picture."""
    from ...core import live_contracts, motor_groups as mg
    from ...subconscious import motor_state

    gs = live_contracts.read_live_guardian_state() or {}
    state = gs.get("state")
    guard_engaged = bool(gs.get("guard_mode_engaged"))
    ms = motor_state.read_state() or {}
    primitive = ms.get("current_primitive")
    primitive_active = primitive is not None

    mode = mg.current_mode(state, guard_engaged)
    status = mg.lock_status(mode, primitive_active=primitive_active)
    groups = {
        g.value: {"owner": v["owner"], "state": v["state"].value}
        for g, v in status.items()
    }
    return {
        "mode": mode.value,
        "guard_engaged": guard_engaged,
        "guardian_state": state,
        "current_primitive": primitive,
        "groups": groups,
    }


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY

    @app.get("/motors", tags=["webui"], dependencies=_FAMILY)
    async def motors(request: Request):
        """Legacy Motors URL → Operating Mode Puppet panel (motor controls)."""
        from ..redirects import redirect_preserving_query
        return redirect_preserving_query(request, "/glance?mode=puppet")

    @app.get("/motor_locks", tags=["webui"], dependencies=_FAMILY)
    async def motor_locks() -> JSONResponse:
        """Live snapshot: ``{mode, guard_engaged, guardian_state,
        current_primitive, groups:{base|head|antenna:{owner, state}}}`` where
        state is driving / locked / disabled."""
        return JSONResponse(motor_locks_snapshot())

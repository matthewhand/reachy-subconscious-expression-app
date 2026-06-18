"""Motor-lock diagram tab — a live SVG of which process holds each motor group.

Shows the three motor groups (antenna / head / base) and draws a dotted line
from each to the process currently holding it (subconscious or guard patrol),
animated while that group is actively driving. Makes the single-owner locking
visible: e.g. in guard mode the base is locked to the patrol the whole time,
while head/antenna light up during an expression / head-track / reset.

The live snapshot is computed server-side in :func:`motor_locks_snapshot` from
the guardian state + the motor-state file, via the canonical model in
``motor_groups.py`` (so the diagram and the exclusivity tests share one source
of truth). ``register(app)`` follows the M53 pattern.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse


def motor_locks_snapshot() -> dict:
    """Compute the live per-group lock snapshot. Best-effort: missing live
    state falls back to a safe 'sleep/disabled' picture."""
    from ...core import live_contracts, motor_groups as mg
    from ...subconscious import motor_state

    gs = live_contracts.read_guardian_state() or {}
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

    _render = S._render
    _FAMILY = S._FAMILY

    @app.get("/motors", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def motors(request: Request) -> HTMLResponse:
        """Render the Motors tab: the lock diagram (data via /motor_locks)
        plus the operator controls (reset head, M71 simulation, e-stops) that
        moved here from Signals. The armed wake models feed the
        "simulate wake" picker."""
        try:
            from reachy_subconscious_expression_app.guardian.orchestrator import (
                resolve_wake_models,
            )
            wake_models = list(resolve_wake_models())
        except Exception:
            S.log.debug("resolve_wake_models failed for motors page", exc_info=True)
            wake_models = []
        return _render(request, "motors", wake_models=wake_models)

    @app.get("/motor_locks", tags=["webui"], dependencies=_FAMILY)
    async def motor_locks() -> JSONResponse:
        """Live snapshot: ``{mode, guard_engaged, guardian_state,
        current_primitive, groups:{base|head|antenna:{owner, state}}}`` where
        state is driving / locked / disabled."""
        return JSONResponse(motor_locks_snapshot())

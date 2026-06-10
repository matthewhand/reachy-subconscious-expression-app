"""Behaviour-toggle config routes — auto-sleep (``/autosleep``) and the
antenna-listening animation (``/antenna``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). Both pairs follow the same shape: PUBLIC GET of the
persisted config, FAMILY POST to change it; the subconscious + guardian
re-read the persisted value live, so the WebUI never pokes the motor loop
directly.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict


# ---------- auto-sleep config (toggle + idle timeout) --------------------
#
# Idle auto-sleep is OFF by default (the robot stays energized on idle). This
# lets the operator turn it on + pick the idle timeout from the dashboard; the
# value is persisted and the subconscious + guardian re-read it live. It governs
# only the AUTOMATIC idle nap — explicit "go to sleep" still works.


class _AutoSleepBody(BaseModel):
    """Auto-sleep config: on/off + idle seconds before the motor nap."""

    enabled: bool
    idle_s: float


# ---------- antenna-listening toggle -------------------------------------
#
# The antennas-follow-the-room's-noise animation is OFF by default; this
# toggles it. Persistent + read live by the subconscious motor loop.


class _AntennaBody(BaseModel):
    """Antenna-listening on/off."""

    enabled: bool


class _NightVolumeBody(BaseModel):
    """POST /night_volume body — all fields optional (merge semantics)."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    start: str | None = None        # "HH:MM"
    end: str | None = None          # "HH:MM"
    volume_pct: int | None = None   # 0..100


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    _ERR_400 = S._ERR_400

    @app.get("/autosleep", tags=["control"])
    async def get_autosleep() -> dict:
        """Current auto-sleep config (``enabled`` + ``idle_s``)."""
        from reachy_subconscious_expression_app import autosleep

        enabled, idle_s = autosleep.config()
        return {"enabled": enabled, "idle_s": idle_s}

    @app.post("/autosleep", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_autosleep(body: _AutoSleepBody) -> JSONResponse:
        """Persist auto-sleep config (FAMILY). 400 if ``idle_s`` <= 0. The
        subconscious + guardian re-read it live (within ~a tick)."""
        from reachy_subconscious_expression_app import autosleep

        if not autosleep.set_config(enabled=body.enabled, idle_s=body.idle_s):
            return JSONResponse(
                {"ok": False, "error": "idle_s must be a positive number"},
                status_code=400)
        return JSONResponse({"ok": True, "enabled": body.enabled, "idle_s": body.idle_s})

    @app.get("/night_volume", tags=["control"])
    async def get_night_volume() -> dict:
        """M58 — night-volume status: effective config + current phase
        (day / night / disabled) + the stored pre-night day level."""
        from reachy_subconscious_expression_app import night_volume

        return night_volume.status()

    @app.post("/night_volume", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_night_volume(body: _NightVolumeBody) -> JSONResponse:
        """M58 — persist night-volume config (FAMILY). Merge semantics:
        only the supplied fields change. The scheduler re-reads the file
        every minute, so edits apply without a restart. 400 on a malformed
        HH:MM."""
        from reachy_subconscious_expression_app import night_volume

        try:
            cfg = night_volume.set_config(
                enabled=body.enabled, start=body.start,
                end=body.end, volume_pct=body.volume_pct)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)},
                                status_code=400)
        return JSONResponse({"ok": True, **cfg})

    @app.get("/antenna", tags=["control"])
    async def get_antenna() -> dict:
        """Whether the antennas-follow-noise animation is enabled (default off)."""
        from reachy_subconscious_expression_app import antenna

        return {"enabled": antenna.enabled()}

    @app.post("/antenna", tags=["control"], dependencies=_FAMILY)
    async def set_antenna(body: _AntennaBody) -> JSONResponse:
        """Enable/disable the antennas-follow-noise animation (FAMILY). The
        subconscious picks it up live."""
        from reachy_subconscious_expression_app import antenna

        antenna.set_enabled(body.enabled)
        return JSONResponse({"ok": True, "enabled": body.enabled})

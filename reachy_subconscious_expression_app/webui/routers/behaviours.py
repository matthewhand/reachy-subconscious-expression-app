"""Behaviour-toggle config routes — auto-sleep (``/autosleep``), the
antenna-listening animation (``/antenna``), night volume (``/night_volume``)
and the M70 power panel (``/power``).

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


class _PowerBody(BaseModel):
    """POST /power body — manual power-source override."""
    model_config = ConfigDict(extra="forbid")
    override: str   # "ac" | "battery" | "auto" (auto clears the override)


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
        from reachy_subconscious_expression_app.behaviours import autosleep

        enabled, idle_s = autosleep.config()
        return {"enabled": enabled, "idle_s": idle_s}

    @app.post("/autosleep", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_autosleep(body: _AutoSleepBody) -> JSONResponse:
        """Persist auto-sleep config (FAMILY). 400 if ``idle_s`` <= 0. The
        subconscious + guardian re-read it live (within ~a tick)."""
        from reachy_subconscious_expression_app.behaviours import autosleep

        if not autosleep.set_config(enabled=body.enabled, idle_s=body.idle_s):
            return JSONResponse(
                {"ok": False, "error": "idle_s must be a positive number"},
                status_code=400)
        return JSONResponse({"ok": True, "enabled": body.enabled, "idle_s": body.idle_s})

    @app.get("/night_volume", tags=["control"])
    async def get_night_volume() -> dict:
        """M58 — night-volume status: effective config + current phase
        (day / night / disabled) + the stored pre-night day level."""
        from reachy_subconscious_expression_app.audio import night_volume

        return night_volume.status()

    @app.post("/night_volume", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_night_volume(body: _NightVolumeBody) -> JSONResponse:
        """M58 — persist night-volume config (FAMILY). Merge semantics:
        only the supplied fields change. The scheduler re-reads the file
        every minute, so edits apply without a restart. 400 on a malformed
        HH:MM."""
        from reachy_subconscious_expression_app.audio import night_volume

        try:
            cfg = night_volume.set_config(
                enabled=body.enabled, start=body.start,
                end=body.end, volume_pct=body.volume_pct)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)},
                                status_code=400)
        # Include current phase so the badge can update immediately (no extra
        # round-trip needed by the WebUI — it reads b.phase directly).
        st = night_volume.status()
        return JSONResponse({"ok": True, **cfg, "phase": st["phase"]})

    @app.get("/power", tags=["control"])
    async def get_power() -> dict:
        """M70 follow-up — current power-contract state: detected ``source``
        (None until the controller's first tick writes the contract), which
        ``detector`` decided it (``manual_override`` when an operator override
        is forcing the source, else ``auto`` — the detector chain / AC
        fallback), the active feature ``profile`` (safe AC default when the
        contract is missing), and the persisted ``override`` value."""
        from dataclasses import asdict

        from reachy_subconscious_expression_app.behaviours import power

        state = power.read_power_state() or {}
        forced = power.read_manual_override()
        return {
            "source": state.get("source"),
            "detector": "manual_override" if forced is not None else "auto",
            "profile": asdict(power.profile_from_contract()),
            "override": forced.value if forced is not None else "auto",
            "ts": state.get("ts"),
        }

    @app.post("/power", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_power(body: _PowerBody) -> JSONResponse:
        """M70 follow-up — persist the manual power-source override (FAMILY).
        ``ac``/``battery`` force the source; ``auto`` clears the override so
        the detector chain decides. 400 on anything else. The power
        controller's ManualOverrideDetector re-reads the file every poll
        (~10 s), so the change ripples without a restart."""
        from reachy_subconscious_expression_app.behaviours import power

        try:
            power.set_manual_override(body.override)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        forced = power.read_manual_override()
        return JSONResponse(
            {"ok": True, "override": forced.value if forced is not None else "auto"})

    @app.get("/antenna", tags=["control"])
    async def get_antenna() -> dict:
        """Whether the antennas-follow-noise animation is enabled (default off)."""
        from reachy_subconscious_expression_app.behaviours import antenna

        return {"enabled": antenna.enabled()}

    @app.post("/antenna", tags=["control"], dependencies=_FAMILY)
    async def set_antenna(body: _AntennaBody) -> JSONResponse:
        """Enable/disable the antennas-follow-noise animation (FAMILY). The
        subconscious picks it up live."""
        from reachy_subconscious_expression_app.behaviours import antenna

        antenna.set_enabled(body.enabled)
        return JSONResponse({"ok": True, "enabled": body.enabled})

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


class _AudioNormalizeBody(BaseModel):
    """Peak audio-normalization config: on/off + target peak (0 < t <= 1)."""

    enabled: bool
    target: float


# ---------- antenna-listening toggle -------------------------------------
#
# The antennas-follow-the-room's-noise animation is OFF by default; this
# toggles it. Persistent + read live by the subconscious motor loop.


class _AntennaBody(BaseModel):
    """Antenna-listening on/off."""

    enabled: bool


class _BootModeBody(BaseModel):
    """POST /boot_mode body — what the robot does on power-up."""
    model_config = ConfigDict(extra="forbid")
    mode: str   # "sleep" | "awake" | "guard"


class _ListeningBody(BaseModel):
    """Listening master-switch on/off (the wake-word mic gate)."""
    enabled: bool


class _BootChimeBody(BaseModel):
    """Boot-chime on/off (the 'I'm up' startup sound)."""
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
    quiet_notifications: bool | None = None  # also hold notifications overnight


class _SpeakerVolumeBody(BaseModel):
    """POST /audio/volume — set ALSA playback percent (topbar volume)."""
    model_config = ConfigDict(extra="forbid")
    volume_pct: int  # 0..100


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

    # ---------- audio peak-normalization (toggle + target peak) -----------
    #
    # OFF by default. When on, every TTS clip is peak-normalized at the audio
    # sink so quiet engines (e.g. supertonic) match loud ones (piper) without
    # touching ALSA volume. Persisted; the sink re-reads it live per clip.

    @app.get("/audio/normalize", tags=["control"])
    async def get_audio_normalize() -> dict:
        """Current audio-normalization config (``enabled`` + ``target``)."""
        from reachy_subconscious_expression_app.tts import normalize

        enabled, target = normalize.config()
        return {"enabled": enabled, "target": target}

    @app.post("/audio/normalize", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_audio_normalize(body: _AudioNormalizeBody) -> JSONResponse:
        """Persist audio-normalization config (FAMILY). 400 if ``target`` is
        outside ``(0, 1]``. The audio sink re-reads it live (next clip)."""
        from reachy_subconscious_expression_app.tts import normalize

        if not normalize.set_config(enabled=body.enabled, target=body.target):
            return JSONResponse(
                {"ok": False, "error": "target must be in (0, 1]"},
                status_code=400)
        return JSONResponse({"ok": True, "enabled": body.enabled, "target": body.target})

    # ---------- speaker volume (ALSA PCM; topbar slider) -----------------
    #
    # Distinct from SFX mute-all (policy latch) and night-volume schedule.
    # GET is public (read-only level); POST is FAMILY.

    @app.get("/audio/volume", tags=["control"])
    async def get_audio_volume() -> dict:
        """Current ALSA playback percent + mute-all honesty fields."""
        from reachy_subconscious_expression_app.expression import animation_audio as aa

        return aa.current_playback_volume()

    @app.post("/audio/volume", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_audio_volume(body: _SpeakerVolumeBody) -> JSONResponse:
        """Set ALSA playback percent (0..100). FAMILY.

        Raising volume while mute-all is latched exits mute-all and applies
        the operator level. Setting 0 alone does not create a mute-all latch
        (use the SFX menu for that).
        """
        from reachy_subconscious_expression_app.expression import animation_audio as aa

        try:
            pct = int(body.volume_pct)
        except (TypeError, ValueError):
            return JSONResponse(
                {"ok": False, "error": "volume_pct must be an integer 0..100"},
                status_code=400)
        if pct < 0 or pct > 100:
            return JSONResponse(
                {"ok": False, "error": "volume_pct must be in 0..100"},
                status_code=400)
        info = aa.set_playback_volume(pct)
        if not info.get("ok", False):
            return JSONResponse(
                {"ok": False, "error": info.get("error") or "volume set failed",
                 **{k: v for k, v in info.items() if k != "ok"}},
                status_code=500)
        return JSONResponse({"ok": True, **info})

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
                end=body.end, volume_pct=body.volume_pct,
                quiet_notifications=body.quiet_notifications)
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

    @app.get("/boot_mode", tags=["control"])
    async def get_boot_mode() -> dict:
        """What the robot does on power-up: ``sleep`` (rest until a wake-word),
        ``awake`` (energised + listening — the default), or ``guard`` (enter the
        watchful patrol). Persisted; the guardian reads it once at startup."""
        from reachy_subconscious_expression_app.guard import boot

        return {"mode": boot.mode(), "options": list(boot.VALID_MODES)}

    @app.post("/boot_mode", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_boot_mode(body: _BootModeBody) -> JSONResponse:
        """Persist the on-boot mode (FAMILY). 400 on anything outside
        sleep/awake/guard. Takes effect on the NEXT boot — the guardian reads
        the mode once at startup (a restart is needed to apply a change to a
        running robot), so unlike the live toggles this one is not hot-applied."""
        from reachy_subconscious_expression_app.guard import boot

        try:
            boot.set_mode(body.mode)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": True, "mode": boot.mode()})

    @app.get("/webui-cert.pem", tags=["webui"])
    async def webui_tls_cert() -> Response:
        """Self-signed WebUI TLS cert (trust this so https://…:8083 loads)."""
        from fastapi.responses import Response as _Resp
        from ..tls import cert_paths
        cert, _key = cert_paths()
        if not cert.is_file():
            return JSONResponse({"ok": False, "error": "no cert"}, status_code=404)
        data = cert.read_bytes()
        return _Resp(
            data,
            media_type="application/x-pem-file",
            headers={"Content-Disposition": 'attachment; filename="reachy-webui.pem"'},
        )

    @app.get("/control/private", tags=["control"])
    async def get_private_mode() -> dict:
        """On-device (Private) vs off-device network services.

        Private means piper + huggingface on this robot. Off means LAN or
        cloud APIs (LiteLLM, Breeze, Whisper-on-LAN, HF realtime).
        """
        import os
        from reachy_subconscious_expression_app.core.provider_mode import (
            compute_overall, is_private, load,
        )
        state = load()
        mode = str(state.get("mode") or compute_overall(state.get("features") or {}))
        return {
            "enabled": is_private(),
            "mode": mode,
            "conversation_backend": (
                os.environ.get("CONVERSATION_BACKEND") or ""
            ).strip().lower() or None,
        }

    @app.post("/control/private", tags=["control"], dependencies=_FAMILY)
    async def set_private_mode(body: _ListeningBody) -> JSONResponse:
        """FAMILY. On = onboard defaults. Off = network SaaS/LAN upgrade."""
        from reachy_subconscious_expression_app.conscious.conv_saas_upgrade_tool import (
            downgrade_to_onboard, upgrade_to_saas,
        )
        from reachy_subconscious_expression_app.core.provider_mode import is_private
        if body.enabled:
            result = downgrade_to_onboard()
        else:
            result = upgrade_to_saas()
        return JSONResponse({
            "ok": True,
            "enabled": is_private(),
            **{k: result.get(k) for k in ("mode", "status", "features") if k in result},
        })

    @app.get("/camera/stream", tags=["control"])
    async def get_camera_stream() -> dict:
        """Whether the persistent camera stream (JPEG + optional RTSP) is on.

        Survives closing the WebUI. The guardian keeps publishing frames while
        this is enabled; ffmpeg (if installed) serves ``rtsp://<host>:8554/live``.
        """
        from reachy_subconscious_expression_app.behaviours import camera_stream

        return camera_stream.status()

    @app.post("/camera/stream", tags=["control"], dependencies=_FAMILY)
    async def set_camera_stream(body: _ListeningBody) -> JSONResponse:
        """Enable/disable the persistent camera stream (FAMILY).

        Off stops extra capture ticks and the RTSP publisher. On asks the
        guardian to keep grabbing frames even with no browser tab open.
        """
        from reachy_subconscious_expression_app.behaviours import camera_stream

        camera_stream.set_enabled(body.enabled)
        return JSONResponse({"ok": True, **camera_stream.status()})

    @app.get("/listening", tags=["control"])
    async def get_listening() -> dict:
        """Whether the wake-word mic is live (default ON). The master switch on
        top of the per-word armed-set: off = the robot ignores wake-words
        entirely without forgetting which words were armed."""
        from reachy_subconscious_expression_app.behaviours import listening

        return {"enabled": listening.enabled()}

    @app.post("/listening", tags=["control"], dependencies=_FAMILY)
    async def set_listening(body: _ListeningBody) -> JSONResponse:
        """Enable/disable the wake-word mic (FAMILY). The guardian re-reads this
        live each reconcile tick and pauses/resumes the listener within ~1-2s —
        no restart, and the configured armed-set is left untouched. While off,
        wake the robot from the Sleep/Wake controls instead of by voice."""
        from reachy_subconscious_expression_app.behaviours import listening

        if body.enabled and listening.held_by_conversation():
            # Operator explicitly turned the mic on: drop a stale chat hold
            # (conscious.alive is not a live turn).
            listening.PREV_FILE.unlink(missing_ok=True)
        listening.set_enabled(body.enabled)
        return JSONResponse({"ok": True, "enabled": body.enabled})

    @app.get("/boot_chime", tags=["control"])
    async def get_boot_chime() -> dict:
        """Whether a chime plays on boot (default ON) — an audible 'I'm up' cue
        that fires even in a silent disabled/sleep boot."""
        from reachy_subconscious_expression_app.behaviours import boot_chime

        return {"enabled": boot_chime.enabled()}

    @app.post("/boot_chime", tags=["control"], dependencies=_FAMILY)
    async def set_boot_chime(body: _BootChimeBody) -> JSONResponse:
        """Enable/disable the boot chime (FAMILY). Takes effect on the next
        boot — it's played once at guardian startup."""
        from reachy_subconscious_expression_app.behaviours import boot_chime

        boot_chime.set_enabled(body.enabled)
        return JSONResponse({"ok": True, "enabled": body.enabled})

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

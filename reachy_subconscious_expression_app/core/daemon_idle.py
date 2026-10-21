"""Issue #111 — supported-only hooks for the reachy_mini daemon idle cuts.

The guardian may lower the daemon control/telemetry rate, or pause the
WebRTC encoder, ONLY through a documented daemon API or config. The
vendored ``reachy_mini`` package is never patched.

Stock daemon (reachy_mini 1.8):

* Control loop frequency is hardcoded at 50 Hz in ``RobotBackend``. There
  is no HTTP, CLI, or config knob. ``GET /openapi.json`` is probed for a
  future ``*control_frequency*`` / ``*loop_frequency*`` / ``*telemetry_rate*``
  path; if one appears, we POST ``{"hz": ...}`` to it.
* ``POST /api/media/release`` stops the whole GStreamer pipeline, including
  the local camera IPC Statue needs for wave-to-wake. We never call it.
  There is no encoder-only pause. ``--no-media`` is a start-time flag and
  would also drop the camera.

Expected CPU (motors-off Statue load audit) and restart notes live in
:data:`EXPECTED_SAVINGS`.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any

from . import daemon_motors

log = logging.getLogger("daemon_idle")

IDLE_CONTROL_HZ = 10.0
FULL_CONTROL_HZ = 50.0

_FREQ_PATH_MARKERS = (
    "control_frequency",
    "loop_frequency",
    "telemetry_rate",
    "set_control_frequency",
)
_ENCODER_PAUSE_MARKERS = (
    "webrtc/pause",
    "encoder/pause",
    "encoder/stop",
    "webrtc/stop",
)
_MEDIA_RELEASE = "media/release"

EXPECTED_SAVINGS: dict[str, dict[str, Any]] = {
    "wake_words": {
        "cores": 0.27,
        "note": "one okay_nabu model instead of six",
        "needs_daemon_restart": False,
    },
    "control_rate": {
        "cores": 0.32,
        "note": (
            "daemon 50 Hz loop has no supported runtime knob; ~0.32 cores is "
            "the potential saving if/when one lands. Our watchdog poll slows "
            "while motors are off. A future CLI/config flag would need a "
            "daemon restart."
        ),
        "needs_daemon_restart": True,
    },
    "rtsp": {
        "cores": 0.14,
        "note": "our RTSP re-publisher 5 fps → 1 fps in Statue/Sleep",
        "needs_daemon_restart": False,
    },
    "idle_encoder": {
        "cores": 0.29,
        "note": (
            "daemon H.264 WebRTC encoder has no viewer-aware pause. "
            "release_media() would also stop local camera IPC (wave-to-wake)."
        ),
        "needs_daemon_restart": False,
    },
}


def _base() -> str | None:
    return daemon_motors.base_url()


def _urlopen(url: str, *, data: bytes | None = None, method: str = "GET",
             timeout_s: float = 1.0):
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    return urllib.request.urlopen(req, timeout=timeout_s)


def _fetch_openapi(timeout_s: float = 1.0) -> dict:
    base = _base()
    if base is None:
        return {}
    try:
        with _urlopen(f"{base}/openapi.json", timeout_s=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        log.debug("daemon openapi unavailable", exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def _matching_paths(openapi: dict, markers: tuple[str, ...]) -> list[str]:
    paths = openapi.get("paths")
    if not isinstance(paths, dict):
        return []
    found: list[str] = []
    for path in paths:
        key = str(path).lower()
        if any(m in key for m in markers):
            found.append(str(path))
    return found


def probe_control_rate() -> dict[str, Any]:
    """Look for a supported control/telemetry-rate knob. Never raises."""
    paths = _matching_paths(_fetch_openapi(), _FREQ_PATH_MARKERS)
    if not paths:
        return {
            "supported": False,
            "applied": False,
            "endpoint": None,
            "reason": (
                "no supported daemon control-rate knob "
                "(control_loop_frequency is hardcoded at 50 Hz)"
            ),
        }
    return {
        "supported": True,
        "applied": False,
        "endpoint": paths[0],
        "reason": f"openapi path {paths[0]}",
    }


def _set_control_rate(hz: float) -> dict[str, Any]:
    probe = probe_control_rate()
    if not probe["supported"]:
        return probe
    base = _base()
    if base is None:
        probe["reason"] = "daemon client disabled"
        return probe
    endpoint = str(probe["endpoint"])
    url = f"{base}{endpoint}"
    try:
        body = json.dumps({"hz": float(hz)}).encode("utf-8")
        with _urlopen(url, data=body, method="POST", timeout_s=2.0) as resp:
            ok = 200 <= int(getattr(resp, "status", 200)) < 300
    except Exception:  # noqa: BLE001
        log.debug("set control rate failed", exc_info=True)
        probe["reason"] = "supported endpoint failed"
        return probe
    probe["applied"] = bool(ok)
    probe["hz"] = float(hz)
    probe["reason"] = "ok" if ok else "non-2xx"
    return probe


def apply_idle_control_rate() -> dict[str, Any]:
    """Ask the daemon for ~10 Hz while motors are off, if a knob exists."""
    return _set_control_rate(IDLE_CONTROL_HZ)


def restore_control_rate() -> dict[str, Any]:
    """Restore the full ~50 Hz rate before torque-on or wake."""
    return _set_control_rate(FULL_CONTROL_HZ)


def probe_webrtc_encoder_pause() -> dict[str, Any]:
    """Look for a viewer-aware encoder pause that keeps local camera IPC."""
    openapi = _fetch_openapi()
    paths = _matching_paths(openapi, _ENCODER_PAUSE_MARKERS)
    paths = [p for p in paths if _MEDIA_RELEASE not in p.lower()]
    if not paths:
        return {
            "supported": False,
            "applied": False,
            "endpoint": None,
            "reason": (
                "no supported encoder-only pause; POST /api/media/release "
                "stops local camera IPC needed for wave-to-wake"
            ),
        }
    return {
        "supported": True,
        "applied": False,
        "endpoint": paths[0],
        "reason": f"openapi path {paths[0]}",
    }


def pause_idle_encoder() -> dict[str, Any]:
    """Pause the daemon WebRTC encoder if a camera-safe API exists.

    Never calls ``/api/media/release``.
    """
    return probe_webrtc_encoder_pause()

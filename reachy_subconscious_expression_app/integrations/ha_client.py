"""Tiny shared HA client used by the home_assistant_* conv-app tools (M30).

Each tool is a `Tool` subclass that delegates HTTP here. Keeps the env
reading, URL normalisation, and bearer-auth in one place so all three
tools agree on the contract.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("ha_client")

DEFAULT_TIMEOUT_S = 6.0


def _dotenv_get(key: str) -> str | None:
    """HA_* from the credentials .env if the process env is empty (WebUI)."""
    paths: list[Path] = []
    override = (os.environ.get("REACHY_ENV_FILE") or "").strip()
    if override:
        paths.append(Path(override).expanduser())
    paths.append(Path.home() / ".config" / "reachy" / ".env")
    paths.append(Path.home() / "reachy-boot" / ".env")
    seen: set[Path] = set()
    for p in paths:
        try:
            p = p.resolve()
        except Exception:
            continue
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() != key:
                    continue
                val = v.strip().strip('"').strip("'")
                return val or None
        except Exception:
            continue
    return None


def ha_url() -> str | None:
    """Return HA base URL with any trailing slash removed, or None if unset."""
    u = os.environ.get("HA_URL") or _dotenv_get("HA_URL")
    if not u:
        return None
    return u.rstrip("/")


def ha_token() -> str | None:
    return os.environ.get("HA_TOKEN") or _dotenv_get("HA_TOKEN") or None


def _ensure_env() -> tuple[str | None, dict | None]:
    """Resolve URL + auth headers; return (None, {"error": ...}) if not configured."""
    url = ha_url()
    tok = ha_token()
    if not url:
        return None, {
            "ok": False,
            "error": "HA_URL env var is not set",
            "hint": "Export HA_URL=http://<your-ha-host>:8123 or add to ~/reachy-boot/.env",
        }
    if not tok:
        return None, {
            "ok": False,
            "error": "HA_TOKEN env var is not set",
            "hint": "Generate a Long-Lived Access Token in HA profile and export HA_TOKEN=...",
        }
    return url, {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _hint_for_status(code: int) -> str:
    """Return a one-line hint to help debug a common HA HTTP error."""
    if code == 401:
        return "401 = bad bearer token; check HA_TOKEN is current + not revoked."
    if code == 403:
        return "403 = token lacks permission for that endpoint."
    if code == 404:
        return "404 = entity_id or path doesn't exist; verify in HA developer tools."
    if code == 400:
        return "400 = HA rejected the body; light.turn_on needs entity_id (e.g. 'all')."
    if code >= 500:
        return f"{code} = HA itself failed; check HA logs."
    return f"HTTP {code} from HA."


def ha_get(path: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """GET ${HA_URL}${path}. Returns {ok: bool, data: ..., error: ...}."""
    url, headers_or_err = _ensure_env()
    if url is None:
        return headers_or_err  # type: ignore[return-value]
    full = f"{url}{path}"
    try:
        resp = httpx.get(full, headers=headers_or_err, timeout=timeout_s)
    except Exception as e:
        log.exception("ha_get failed for %s", path)
        return {"ok": False, "error": f"network error: {e}"}
    try:
        resp.raise_for_status()
    except Exception as e:
        return {"ok": False, "error": f"HTTP {resp.status_code}: {e}",
                "hint": _hint_for_status(resp.status_code)}
    try:
        return {"ok": True, "data": resp.json()}
    except Exception:
        return {"ok": True, "data": resp.text}


def ha_post(path: str, body: dict | None = None, *,
            timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """POST ${HA_URL}${path} with JSON body."""
    url, headers_or_err = _ensure_env()
    if url is None:
        return headers_or_err  # type: ignore[return-value]
    full = f"{url}{path}"
    try:
        resp = httpx.post(full, headers=headers_or_err, json=body or {}, timeout=timeout_s)
    except Exception as e:
        log.exception("ha_post failed for %s", path)
        return {"ok": False, "error": f"network error: {e}"}
    try:
        resp.raise_for_status()
    except Exception as e:
        return {"ok": False, "error": f"HTTP {resp.status_code}: {e}",
                "hint": _hint_for_status(resp.status_code)}
    # HA sometimes returns text (e.g. template renders), sometimes JSON.
    ct = resp.headers.get("content-type", "")
    if "json" in ct:
        try:
            return {"ok": True, "data": resp.json()}
        except Exception:
            pass
    return {"ok": True, "data": resp.text}


def get_states(*, timeout_s: float = DEFAULT_TIMEOUT_S) -> dict:
    """Convenience: GET /api/states.

    Returns the same ``{ok, data, ...}`` envelope as :func:`ha_get`; ``data``
    is the full entity-state list when ``ok``. Used by the guard light alarm
    (M98) to enumerate lights, and by entity_search.
    """
    return ha_get("/api/states", timeout_s=timeout_s)


def call_service(
    domain: str,
    service: str,
    data: dict | None = None,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict:
    """Call a Home Assistant service: POST /api/services/<domain>/<service>.

    Thin wrapper over :func:`ha_post` so all callers share env/auth/error
    handling. ``data`` is the service payload (e.g. ``{"entity_id": "light.x",
    "rgb_color": [255, 0, 0]}``). Returns the ``{ok, data, ...}`` envelope.

    Low-latency by design: the guard light-alarm strobe (M98) fires these
    CONCURRENTLY from a thread pool at ~1.4 Hz, so the per-call timeout matters
    — pass a short ``timeout_s`` to keep a slow/offline light from stalling a
    strobe tick. The credentials (HA_URL/HA_TOKEN) are resolved by ``ha_post``
    via the env populated from the user's .env; the token is never logged.
    """
    return ha_post(f"/api/services/{domain}/{service}", data or {},
                   timeout_s=timeout_s)

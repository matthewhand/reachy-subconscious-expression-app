"""Tiny shared HA client used by the home_assistant_* conv-app tools (M30).

Each tool is a `Tool` subclass that delegates HTTP here. Keeps the env
reading, URL normalisation, and bearer-auth in one place so all three
tools agree on the contract.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

log = logging.getLogger("ha_client")

DEFAULT_TIMEOUT_S = 6.0


def ha_url() -> str | None:
    """Return HA base URL with any trailing slash removed, or None if unset."""
    u = os.environ.get("HA_URL")
    if not u:
        return None
    return u.rstrip("/")


def ha_token() -> str | None:
    return os.environ.get("HA_TOKEN") or None


def _ensure_env() -> tuple[str | None, dict | None]:
    """Resolve URL + auth headers; return (None, {"error": ...}) if not configured."""
    url = ha_url()
    tok = ha_token()
    if not url:
        return None, {"ok": False, "error": "HA_URL env var is not set"}
    if not tok:
        return None, {"ok": False, "error": "HA_TOKEN env var is not set"}
    return url, {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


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
        return {"ok": False, "error": f"HTTP {resp.status_code}: {e}"}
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
        return {"ok": False, "error": f"HTTP {resp.status_code}: {e}"}
    # HA sometimes returns text (e.g. template renders), sometimes JSON.
    ct = resp.headers.get("content-type", "")
    if "json" in ct:
        try:
            return {"ok": True, "data": resp.json()}
        except Exception:
            pass
    return {"ok": True, "data": resp.text}

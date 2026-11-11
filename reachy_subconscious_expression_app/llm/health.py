"""LLM-backend health — record real call outcomes + expose a health snapshot.

Every LLM-backed feature here (notification classify / interpret / batch
summary, the M78 expression selector) **silently falls back to rules** on any
failure: a misconfigured key, an unreachable proxy, or a model that rejects the
structured-output schema all surface to the operator as "the robot just stopped
being clever" — with nothing on the dashboard to say why. The handover's "LLM
failing on every notification" went unnoticed for exactly this reason.

This module closes that gap. Each call site wraps itself with :func:`tracked`,
which records the outcome (ok / failed, latency, a short detail) to a small
state file and logs ONCE on a health transition. The WebUI reads
:func:`snapshot` to render a health chip. It also reports whether a backend is
configured at all (:func:`configured`), so "unconfigured" is distinguished from
"configured but failing".

Best-effort throughout: recording never raises and never alters the wrapped
call's own result. All writers run in the single folded-guardian process, so a
process-local lock serialises the read-modify-write; the WebUI only reads.

Env overrides: ``REACHY_LLM_HEALTH_FILE`` (state path),
``REACHY_LLM_HEALTH_STALE_S`` (an outcome older than this is "stale" — no
recent calls, treated as unknown rather than healthy).
"""

from __future__ import annotations

import functools
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..core.state_paths import persistent_path

log = logging.getLogger("llm.health")

# The LLM-backed features we track, in display order.
FEATURES: tuple[str, ...] = ("classify", "interpret", "batch", "expression")

HEALTH_FILE: Path = persistent_path("REACHY_LLM_HEALTH_FILE", "llm-health")

# An outcome older than this means "no recent calls" — reported as stale/unknown
# rather than implying the backend is currently healthy.
STALE_AFTER_S: float = float(os.environ.get("REACHY_LLM_HEALTH_STALE_S", "3600"))

# Serialises the read-modify-write of the shared state file. All writers live in
# the one folded-guardian process, so a process-local lock is sufficient.
_write_lock = threading.Lock()
# In-process memory of the last ok/fail per feature, for log-once-on-transition.
_last_ok: dict[str, bool] = {}


def _health_file() -> Path:
    """Resolve the state-file path on every call.

    Re-resolves ``REACHY_LLM_HEALTH_FILE`` each time (the ``recency_file()``
    pattern) so a redirect set AFTER import — the conftest per-test isolation,
    or an ops override — is honoured. Without this, the import-time
    ``HEALTH_FILE`` constant pins the real state dir and any test touching a
    decorated LLM call pollutes the live robot's health file."""
    return persistent_path("REACHY_LLM_HEALTH_FILE", "llm-health")


# ---- config detection ----------------------------------------------------


def configured() -> dict:
    """Which analysis backend is configured (no network call).

    Mirrors the resolution in ``llm.llm_models.analysis_endpoint()``:
    local/LiteLLM endpoint when ``is_local`` is True, else the HF router
    when a token is present, else nothing.
    """
    backend = "none"
    base_url: str | None = None
    model = "large"
    is_local = False
    try:
        from .llm_models import analysis_endpoint
        ep = analysis_endpoint()
        is_local = bool(ep.get("is_local"))
        if is_local:
            base_url = ep.get("base_url")
            backend = "local" if base_url else "none"
            model = ep.get("model") or "large"
        elif ep.get("api_key"):
            backend = "hf-router"
            base_url = ep.get("base_url")
            model = ep.get("model") or "large"
    except Exception:  # noqa: BLE001 — never let detection raise
        pass
    return {
        "configured": backend != "none",
        "backend": backend,
        "base_url": base_url,
        "model": model,
        "is_local": is_local,
    }


# ---- outcome recording ---------------------------------------------------


def record_call(feature: str, ok: bool, *, latency_ms: float | None = None,
                detail: str = "") -> None:
    """Record one LLM call outcome (best-effort; never raises).

    Logs ONCE when a feature transitions healthy<->failing so a degraded
    backend is visible in the journal without spamming every call."""
    try:
        prev = _last_ok.get(feature)
        if prev is not ok:
            if ok:
                log.info("llm-health: %s recovered (%.0fms)", feature,
                         latency_ms or 0.0)
            else:
                log.warning("llm-health: %s FAILING (%s) — falling back to "
                            "rules", feature, detail or "no detail")
        _last_ok[feature] = ok
        entry = {"ok": bool(ok), "latency_ms": latency_ms,
                 "detail": detail, "ts": time.time()}
        p = _health_file()
        with _write_lock:
            data: dict[str, Any] = {}
            try:
                data = json.loads(p.read_text())
                if not isinstance(data, dict):
                    data = {}
            except (FileNotFoundError, OSError, ValueError):
                data = {}
            data[feature] = entry
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(data))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
    except Exception:  # noqa: BLE001 — health bookkeeping must never break a call
        log.debug("llm-health record_call failed (non-fatal)", exc_info=True)


def tracked(feature: str) -> Callable:
    """Decorator: time a call + record its outcome as ``feature``.

    A non-None return is healthy; None (the universal "fell back to rules"
    signal here) or a raised exception is a failure. Re-raises exceptions
    unchanged so behaviour is identical to the undecorated function."""
    def deco(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            t0 = time.time()
            try:
                result = fn(*args, **kwargs)
            except Exception as e:  # noqa: BLE001
                record_call(feature, False, latency_ms=(time.time() - t0) * 1000,
                            detail=f"{type(e).__name__}: {e}"[:120])
                raise
            record_call(feature, result is not None,
                        latency_ms=(time.time() - t0) * 1000,
                        detail="" if result is not None else "returned None")
            return result
        return wrapper
    return deco


# ---- snapshot for the WebUI ----------------------------------------------


def _feature_status(entry: dict | None, now: float) -> str:
    """ok | failing | stale | never for one feature's last recorded outcome."""
    if not entry:
        return "never"
    if (now - float(entry.get("ts", 0.0))) > STALE_AFTER_S:
        return "stale"
    return "ok" if entry.get("ok") else "failing"


def snapshot() -> dict:
    """Health view for ``GET /llm/health`` and the dashboard chip.

    Combines config detection with the last recorded per-feature outcomes into
    one overall status:

      * ``unconfigured`` — no analysis backend configured at all.
      * ``failing``      — at least one feature failed on its last recent call.
      * ``ok``           — every recent feature succeeded.
      * ``unknown``      — configured, but no recent calls to judge by.
    """
    cfg = configured()
    now = time.time()
    data: dict[str, Any] = {}
    try:
        data = json.loads(_health_file().read_text())
        if not isinstance(data, dict):
            data = {}
    except (FileNotFoundError, OSError, ValueError):
        data = {}

    features = []
    any_failing = any_ok = any_recent = False
    for name in FEATURES:
        entry = data.get(name) if isinstance(data.get(name), dict) else None
        status = _feature_status(entry, now)
        if status == "failing":
            any_failing = True
            any_recent = True
        elif status == "ok":
            any_ok = True
            any_recent = True
        features.append({
            "feature": name,
            "status": status,
            "latency_ms": (entry or {}).get("latency_ms"),
            "detail": (entry or {}).get("detail", ""),
            "age_s": (now - float(entry["ts"])) if entry and entry.get("ts") else None,
        })

    if not cfg["configured"]:
        overall = "unconfigured"
    elif any_failing:
        overall = "failing"
    elif any_ok:
        overall = "ok"
    elif not any_recent:
        overall = "unknown"
    else:
        overall = "ok"

    return {"overall": overall, **cfg, "features": features}

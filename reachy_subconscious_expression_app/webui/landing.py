"""M49.3 — self-describing JSON landing endpoint (`GET /api`).

Collapses 5+ exploratory GETs into one and advertises the API surface for
external agents (LLM tools, dashboards, monitoring) that wake up cold and
need to learn "where do I go to discover everything else?"

Why this module is separate from `server.py`:
- Keeps `server.py` from sprawling. The landing payload pulls together
  helpers from notifications, personas, motor_state, and introspects
  `app.routes` — that's enough surface area to warrant its own file.
- The endpoint registers via `register_landing(app)` so it sits next to
  the other top-level routes (after /health) once `server.py` calls it.

Contract:
- `GET /api` returns 200 even when one of the status sub-blocks fails;
  the broken block is reported as `null`. Same isolation rule as
  M49.4's `/state` aggregator — external agents can rely on the
  top-level shape being stable.
- Pydantic models below land in the OpenAPI schema so clients can
  generate typed bindings.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from pydantic import BaseModel

from .auth import _current_mode, require_tier


log = logging.getLogger("webui.landing")


# Hardcoded fallback if pyproject can't be read at runtime — keeps the
# endpoint useful in a stripped-down container build. Updated when the
# package version bumps.
_FALLBACK_VERSION = "0.0.1"
_SERVICE_NAME = "reachy-subconscious-expression"


def _read_version() -> str:
    """Best-effort version read. Tries importlib.metadata first (the
    canonical source for installed packages), then falls back to the
    hardcoded constant. Never raises — version reporting must never
    crash the landing endpoint."""
    try:
        from importlib.metadata import version, PackageNotFoundError
        try:
            return version("reachy_subconscious_expression_app")
        except PackageNotFoundError:
            return _FALLBACK_VERSION
    except Exception:
        return _FALLBACK_VERSION


# ---------- Pydantic response models -------------------------------------


class LandingDocs(BaseModel):
    """Pointers to the discoverability surfaces an agent needs next."""

    openapi: str = "/openapi.json"
    swagger: str = "/docs"
    redoc: str = "/redoc"
    vocabulary: str = "/notify/vocabulary"
    websocket_state: str = "/ws/state"
    state_aggregator: str = "/state"


class LandingAuth(BaseModel):
    scheme: str
    note: str


class LandingPersona(BaseModel):
    id: str
    display_name: str


class LandingQueueStatus(BaseModel):
    backend: str       # "jsonl" | "mqtt"
    pending: int
    urgent_pending: int


class LandingQuietStatus(BaseModel):
    active: bool
    ends_at: float | None


class LandingStatus(BaseModel):
    """Snapshot of the most agent-useful live fields. Deliberately a
    subset of `/state` — this block answers "is the robot awake right now
    and who are you talking to?" without forcing a second hop."""

    awake: bool | None
    current_persona: LandingPersona | None
    queue: LandingQueueStatus | None
    quiet_mode: LandingQuietStatus | None
    intro_pool_mode: str | None


class LandingResponse(BaseModel):
    """Self-describing landing payload returned by `GET /api`.

    The shape is intentionally agent-friendly: short top-level keys,
    every link is an absolute path on this same server, and the
    `categories` block groups every route by purpose so an LLM can
    pick a starting point without parsing the whole OpenAPI schema.
    """

    service: str
    version: str
    started_at: str           # ISO-8601 UTC
    uptime_s: int
    docs: LandingDocs
    auth: LandingAuth
    categories: dict[str, list[str]]
    status: LandingStatus
    tip: str


# ---------- status sub-block builders ------------------------------------
#
# Each helper runs inside `_safe(...)` from server.py; per the contract a
# failing helper returns None and the field becomes null, but the response
# still 200s. Helpers never raise on the happy path.


def _build_persona() -> dict | None:
    from reachy_subconscious_expression_app.identity.personas import current_persona
    p = current_persona()
    # `Persona.name` is the human-facing label ("Nabu"); `id` is the
    # wake-word handle ("okay_nabu"). Landing payload calls the label
    # `display_name` so clients don't confuse it with the id.
    return {"id": p.id, "display_name": p.name}


def _build_queue() -> dict | None:
    """Pending/urgent counts via the live notification queue's fast helpers
    — no jsonl tail-scrape. `urgent_pending` matches the `/state`
    aggregator's definition so the two endpoints agree."""
    from reachy_subconscious_expression_app.notifications import (
        default_queue, NotificationQueue,
    )
    from reachy_subconscious_expression_app.notifications.models import effective_urgency
    q = default_queue()
    stats = q.stats()
    pending = int(stats.get("pending") or 0)
    urgent = 0
    try:
        for item in q.peek_undelivered():
            cls_d = item.classified if isinstance(item.classified, dict) else None
            urg = effective_urgency(
                (item.request or {}).get("urgency"),
                (cls_d or {}).get("urgency"),
            )
            if urg in ("high", "critical"):
                urgent += 1
    except Exception:
        # peek_undelivered shouldn't raise, but if it does we still want
        # a queue block — just with urgent_pending=0 rather than null'ing
        # the entire block.
        urgent = 0
    return {
        "backend": "jsonl" if isinstance(q, NotificationQueue) else "mqtt",
        "pending": pending,
        "urgent_pending": urgent,
    }


def _build_quiet() -> dict | None:
    from reachy_subconscious_expression_app.notifications import (
        quiet_mode_active, quiet_mode_until,
    )
    return {
        "active": bool(quiet_mode_active()),
        "ends_at": quiet_mode_until(),
    }


def _build_intro_pool_mode() -> str | None:
    from reachy_subconscious_expression_app.notifications import (
        intro_pool_mode_active,
    )
    return str(intro_pool_mode_active())


def _build_awake() -> bool | None:
    """Best-effort `awake` flag — inverse of "subconscious is in SLEEPING".

    The guardian's state machine is in-memory (no file contract yet — see
    `_state_guardian` in server.py), so we use the motor-state file's
    freshness as the proxy: a recently-written file means the body service
    is alive, which (today) implies not-sleeping. Returns None if neither
    the file nor an explicit sleep marker is reachable."""
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    path = ms.state_file()
    if not path.exists():
        return None
    try:
        # The same 60s freshness window /state uses for the alive flag.
        age = time.time() - path.stat().st_mtime
        return age <= 60.0
    except OSError:
        return None


def _safe(fn, *, default=None):
    """Sub-block isolation. Mirrors `server._safe` so a broken helper
    becomes a null field rather than a 500."""
    try:
        return fn()
    except Exception:
        log.exception("landing: sub-block %s failed", getattr(fn, "__name__", "?"))
        return default


# ---------- categories block ---------------------------------------------
#
# Group every registered route by URL prefix. URL-prefix is the chosen
# source-of-truth (instead of OpenAPI tags) because it survives even when
# a route forgets to declare a tag, and the spec lists category names
# (notifications/personas/voice/mcp_bridges/backends/credentials/agents/
# lifecycle/ui) that don't 1:1 match the existing M49.2 tag set
# (notifications/expression/state/control/admin/webui/primitives).
#
# Order matters: the FIRST matching prefix wins, so longer prefixes
# come before their parents (e.g. `/personas/current` matches `personas`
# not `lifecycle`).

_PREFIX_TO_CATEGORY: list[tuple[str, str]] = [
    ("/notify", "notifications"),
    ("/pre_prompts", "notifications"),
    ("/personas", "personas"),
    ("/voice", "voice"),
    ("/mcp_bridges", "mcp_bridges"),
    ("/backends", "backends"),
    ("/credentials", "credentials"),
    ("/agents", "agents"),
    ("/skills", "skills"),
    ("/prompts", "admin"),
    ("/primitives", "primitives"),
    ("/express", "expression"),
    ("/sleep", "lifecycle"),
    ("/wake", "lifecycle"),
    ("/health", "lifecycle"),
    ("/state", "lifecycle"),
    ("/api", "lifecycle"),
]


def _categorize(path: str) -> str:
    for prefix, cat in _PREFIX_TO_CATEGORY:
        if path == prefix or path.startswith(prefix + "/"):
            return cat
    return "ui"


def _build_categories(app: FastAPI) -> dict[str, list[str]]:
    """Walk app.routes, drop static/internal entries, group by category.

    Result is sorted within each category for stable output across
    process restarts (so diff-based test assertions stay readable)."""
    grouped: dict[str, set[str]] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue          # Skip /static mount, WebSocketRoute, etc.
        path = route.path
        if path.startswith("/openapi") or path in ("/docs", "/redoc",
                                                    "/docs/oauth2-redirect"):
            continue          # Don't echo the OpenAPI tooling — that's
                              # what the `docs` block is for.
        cat = _categorize(path)
        grouped.setdefault(cat, set()).add(path)
    return {k: sorted(v) for k, v in sorted(grouped.items())}


# ---------- endpoint registration ----------------------------------------


def register_landing(app: FastAPI, *, started_at: float) -> None:
    """Attach `GET /api` to `app`. Called from server.py once at
    module-import time. `started_at` is the wall-clock timestamp of
    server-process start; the helper turns it into both the ISO-8601
    `started_at` field and the `uptime_s` counter on every request."""

    @app.get("/api", response_model=LandingResponse, tags=["state"],
             dependencies=[Depends(require_tier("family"))])
    async def api_landing() -> LandingResponse:
        """Self-describing landing payload.

        External agents should hit this once on startup to learn:
        - Where the OpenAPI schema lives (`docs.openapi`)
        - What routes exist, grouped by purpose (`categories`)
        - Whether the robot is awake right now (`status.awake`)
        - Who they're talking to (`status.current_persona`)
        - What's in the notification queue (`status.queue`)

        Sub-block isolation: a failing status helper returns `null` for
        that block; the response is still 200 with all other blocks
        populated. The categories + docs blocks are always present.
        """
        started_iso = datetime.fromtimestamp(started_at, tz=timezone.utc).isoformat()
        # Wall-clock uptime (matches `started_at` semantics) — spec asks
        # for "uptime_s" not "monotonic" so we deliberately use time.time().
        uptime = max(0, int(round(time.time() - started_at)))

        status_payload: dict[str, Any] = {
            "awake": _safe(_build_awake),
            "current_persona": _safe(_build_persona),
            "queue": _safe(_build_queue),
            "quiet_mode": _safe(_build_quiet),
            "intro_pool_mode": _safe(_build_intro_pool_mode),
        }

        if _current_mode() == "off":
            auth = LandingAuth(scheme="none", note="Auth mode is off; bind to a trusted LAN.")
        else:
            auth = LandingAuth(scheme="bearer", note="Use the configured family or admin token.")

        return LandingResponse(
            service=_SERVICE_NAME,
            version=_read_version(),
            started_at=started_iso,
            uptime_s=uptime,
            docs=LandingDocs(),
            auth=auth,
            categories=_build_categories(app),
            status=LandingStatus(**status_payload),
            tip=("External agents: GET /notify/vocabulary before POSTing "
                 "classifications; GET /state for live snapshots; "
                 "GET /openapi.json for the full schema."),
        )

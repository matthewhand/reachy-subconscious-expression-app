"""FastAPI server for the Reachy Subconscious Expression WebUI.

Twelve HTML nav tabs: overview, wake_words, backends, voice, personas, tools,
skills, agents, credentials, prompts, mcp_bridges, signals. Plus a JSON
discovery surface — /api (landing), /state (aggregator), /primitives,
/primitives/by_mood/{cat}, /notify/vocabulary, /notify/queue_backend.

Sidecar — does not modify the conv app. Reads-mostly + writes for prompts,
credentials, MCP bridges, persona / voice / agent selection, notification
toggles (quiet, batch_summary_llm, intro_pool_mode, interpret_mode), and
the /notify ingress for HA-compatible events.

Live updates come over the WebSocket at /ws/state.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

if os.environ.get("REACHY_DEMO", "").strip().lower() in {"1", "true", "yes", "on"}:
    raise RuntimeError(
        "REACHY_DEMO requires the standalone launcher: "
        "python -m reachy_subconscious_expression_app.webui --demo"
    )

from ..core import live_contracts
from ..core.ephemeral_paths import path_for
from . import rate_limit as _rl
from . import state_source as src
from .auth import require_tier

# M49.6 — sensitivity-tier dependency lists used on each route decorator.
# Three tiers per critic 4's sensitivity matrix:
#   - PUBLIC: the home redirect, health probe, catalogs and static assets.
#     The list is checked in tests/webui/test_auth_hardening_56.py.
#   - FAMILY: token required: /api, /state, /transcript, /config,
#     /glance, /ws/state, /ws/joints, /docs, /redoc, /openapi.json; plus
#     HTML tabs, /notify POSTs, ack, persona/voice select, sleep/wake,
#     GET /notify/quiet, etc.)
#   - ADMIN: admin token, dangerous ops (credentials, MCP bridges,
#     agents, backends/model). Falls back to family token when
#     REACHY_ADMIN_TOKEN is unset — see auth.py for the resolver.
# Loopback (127.0.0.1) clients always pass regardless of tier so on-box
# curl + the in-process TestClient keep working without a token.
_FAMILY = [Depends(require_tier("family"))]
_ADMIN = [Depends(require_tier("admin"))]


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)
log = logging.getLogger("webui")

HERE = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(HERE / "templates"))
STATIC = HERE / "static"

# M49.3 — process start time for the /api landing endpoint's `uptime_s` /
# `started_at` fields. Captured at module-import time so it survives config
# reloads but resets across process restarts (which is the intent: uptime
# means "since the server came up").
_STARTED_AT = time.time()


# ---------- M49.2 — OpenAPI tags + shared error schema ------------------

class ErrorResponse(BaseModel):
    """Shared 4xx response shape across the WebUI HTTP API.

    Every error-returning route in this module returns
    `{"ok": False, "error": "...", "hint": "..."}`. Declaring this model
    on routes via `responses={400: {"model": ErrorResponse, ...}}` lets
    OpenAPI surface it so clients can generate typed error handlers.
    """

    ok: bool = False
    error: str
    hint: str | None = None


tags_metadata = [
    {"name": "notifications",
     "description": "HA-compatible notify endpoints, pre-prompts, quiet mode + batch toggles."},
    {"name": "expression",
     "description": "Voice/persona/narrator routes that drive the body and TTS output."},
    {"name": "state",
     "description": "Liveness probe + live state feed (WebSocket /ws/state, /health)."},
    {"name": "control",
     "description": "Process lifecycle — sleep / wake the guardian."},
    {"name": "admin",
     "description": "Configuration writes — credentials, MCP bridges, backends, agents, prompts, skills."},
    {"name": "primitives",
     "description": "Machine-readable catalog of dance + emotion primitives and mood categories."},
    {"name": "webui",
     "description": "HTML pages that render the management UI (one per nav tab)."},
]


# Issue #56 (C3): the interactive docs + schema were public (they map every
# route, incl. admin ones). Disabled here and re-served family-gated below.
app = FastAPI(
    title="Reachy Subconscious Expression",
    openapi_tags=tags_metadata,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# M51 — one-shot copy of /tmp/reachy-* legacy state into the new XDG
# state dir. Runs at module-import time so it completes BEFORE any route
# handler (or downstream import) touches a persistent state path. Belt-
# and-braces with subconscious/service.py so whichever process starts
# first heals the install; idempotent if both run. Logged at INFO inside
# the helper; failures swallowed (we never block startup).
try:
    from ..core.state_paths import auto_migrate_from_tmp as _m51_auto_migrate
    _m51_migrated = _m51_auto_migrate()
    if _m51_migrated:
        log.info("M51: auto-migrated %d state file(s) from /tmp", _m51_migrated)
except Exception:
    log.exception("M51 auto-migrate raised at webui import (non-fatal)")


# ---------- M49.9 — CORS middleware --------------------------------------
#
# Critic 4 (wave-9 fan-out): "No CORS config → simple form POSTs are NOT
# preflighted and ARE sent → CSRF via any malicious tab on the family
# laptop." Default to an empty allow-list so cross-origin requests fail
# the same-origin check; operators add origins via REACHY_CORS_ORIGINS
# (comma-separated). The HA URL is the canonical entry; future browser
# integrations get added the same way.
#
# `allow_credentials=False` because we use a bearer token in a header,
# not session cookies — so we never need the browser to forward
# credentials, and disallowing them lets us safely allow specific
# origins without opening the CSRF door.

def _cors_origins_from_env() -> list[str]:
    raw = os.environ.get("REACHY_CORS_ORIGINS", "")
    return [o.strip() for o in raw.split(",") if o.strip()]


_CORS_ORIGINS = _cors_origins_from_env()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Reachy-Token"],
)

if _CORS_ORIGINS:
    log.info("CORS: whitelisting origins=%s", _CORS_ORIGINS)
else:
    log.info(
        "CORS: no origins whitelisted (REACHY_CORS_ORIGINS empty); "
        "all cross-origin requests will be blocked by the browser"
    )


# ---------- M49.9 — JSON Content-Type enforcement (option B) -------------
#
# Strategy: exempt the legacy HTMX/Alpine form-submission routes
# (anything in _FORM_EXEMPT_PATHS); everything else POST/PUT/DELETE
# with a body must declare `application/json`. The win: cross-origin
# form POSTs (`application/x-www-form-urlencoded`) are NOT preflighted
# by browsers, so without this check an attacker's tab on the family
# laptop could fire `/notify` silently. Forcing JSON elsewhere makes
# the browser preflight, which CORS then blocks.
#
# The exempt set is exactly the routes that still bind `Form(...)` —
# the admin tabs' AJAX submits send `multipart/form-data` from
# `FormData`, and we can't break those without rewriting the front-end.
# New mutating endpoints should default to JSON bodies, not Form, so
# this list shrinks rather than grows over time.

_FORM_EXEMPT_PATHS = frozenset({
    "/backends/model",
    "/backends/model/test",
    "/backends/model/probe_all",
    "/prompts/save",
    "/voice/select",
    "/voice/preview",
    "/personas/select",
    "/mcp_bridges/toggle",
    "/mcp_bridges/prompt_fragment",
    "/mcp_bridges/tool_filter",
    "/mcp_bridges/add_custom",
    "/mcp_bridges/remove",
    "/mcp_bridges/base",
    "/mcp_bridges/base/clear",
    "/mcp_bridges/test",
    "/notify/mark_delivered",
    "/notify/ack",
    "/notify/narrator",
    "/credentials/set",
    "/credentials/clear",
    "/integrations/config",      # M95 — form POST from the Integrations tab
    "/integrations/secret",      # M95 — token set/clear (multipart FormData)
    "/integrations/test",        # M95 — "Send test message" button
    "/agents/select",
    "/agents/enabled",
    "/agents/submit",
    "/agents/run_sync",
    "/sleep",
    "/wake",
    "/statue_rest",     # issue #89/#96 — form `reason` optional, like /sleep
    "/simulate/wake",   # M71 — form POST from the signals-tab Alpine controls
    "/simulate/text",   # M71
})

_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})


class JSONContentTypeMiddleware(BaseHTTPMiddleware):
    """Reject non-JSON POST/PUT/DELETE bodies on non-exempt routes.

    Skipped when:
      - method is not mutating (GET/HEAD/OPTIONS)
      - path is in the form-exempt set (HTMX/Alpine admin tabs)
      - request has no body (Content-Length=0, or absent w/o chunked)
      - Content-Type starts with `application/json` (the happy path)

    Everything else -> 415 Unsupported Media Type with the standard
    `{ok, error, hint}` envelope.
    """

    async def dispatch(self, request: Request, call_next):
        method = request.method.upper()
        if method not in _MUTATING_METHODS:
            return await call_next(request)
        if request.url.path in _FORM_EXEMPT_PATHS:
            return await call_next(request)
        clen = request.headers.get("content-length")
        if clen is not None and clen.strip() == "0":
            return await call_next(request)
        if clen is None and "transfer-encoding" not in request.headers:
            return await call_next(request)
        ctype = (request.headers.get("content-type") or "").lower()
        if ctype.startswith("application/json"):
            return await call_next(request)
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    f"Unsupported Content-Type {ctype!r}: this endpoint "
                    "requires application/json"
                ),
                "hint": (
                    "Set `Content-Type: application/json` and send a JSON "
                    "body. Form-encoded posts are accepted only on the "
                    "legacy HTMX admin endpoints."
                ),
            },
            status_code=415,
        )


app.add_middleware(JSONContentTypeMiddleware)


# ---------- issue #56 (C4) — token out of URLs, into a cookie -------------
#
# The browser auth flow used to carry ``?token=`` on every page + fetch URL,
# so the secret landed in the uvicorn access log, Referer headers and browser
# history. Now the first HTML navigation with a VALID ``?token=`` is answered
# with a 303 to the same URL minus the token plus an HttpOnly, SameSite=Strict
# cookie; later page loads, fetches and same-origin WebSocket handshakes
# authenticate with the cookie. Header / query auth for scripts (HA
# rest_command, curl) is unchanged. The access log is scrubbed regardless.

from . import auth as _auth  # noqa: E402

_auth.install_log_redaction()


def _is_html_navigation(request: Request) -> bool:
    if request.method not in ("GET", "HEAD"):
        return False
    if request.url.path.startswith("/static"):
        return False
    mode = (request.headers.get("sec-fetch-mode") or "").lower()
    if mode and mode != "navigate":
        return False
    return "text/html" in (request.headers.get("accept") or "").lower()


@app.middleware("http")
async def _token_cookie_middleware(request: Request, call_next):
    raw = request.query_params.get("token")
    tok = raw.strip() if raw else ""
    if tok and _is_html_navigation(request) and _auth.token_valid(tok):
        from urllib.parse import urlencode
        from fastapi.responses import RedirectResponse
        rest = [(k, v) for k, v in request.query_params.multi_items()
                if k != "token"]
        target = request.url.path + (("?" + urlencode(rest)) if rest else "")
        resp = RedirectResponse(target, status_code=303)
        resp.set_cookie(
            _auth.COOKIE_NAME, tok, max_age=_auth.COOKIE_MAX_AGE_S,
            httponly=True, samesite="strict", path="/",
        )
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    response = await call_next(request)
    # Never leak a URL (and any token still in it) to other origins.
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


# ---------- M49.8 — sliding-window rate-limit on /notify -----------------
#
# Closes critic 4: unauthenticated, unrate-limited /notify lets a bad
# tab on the LAN drain the queue / blast the TTS speaker. The limiter
# defaults to 10/min per (source, ip); env REACHY_NOTIFY_RATE_LIMIT_PER_MIN
# tunes the limit, REACHY_RATE_LIMIT_MODE=enforce flips it on. Localhost
# always bypasses so the on-box subconscious + the in-process TestClient
# keep working.

# Routes the limiter watches. /notify is the critical one (free-text
# TTS + LLM input); /notify/ack and /notify/mark_delivered also touch
# the queue and are cheap to throttle the same way.
_RATE_LIMITED_PATHS = frozenset({
    "/notify",
    "/notify/ack",
    "/notify/mark_delivered",
})


class NotifyRateLimitMiddleware(BaseHTTPMiddleware):
    """Per-(source, ip) sliding window on /notify-family POSTs.

    No-op unless REACHY_RATE_LIMIT_MODE=enforce; loopback IPs always
    bypass. On deny: 429 with `Retry-After` seconds + the standard
    `{ok, error, hint}` envelope.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method.upper() != "POST":
            return await call_next(request)
        if request.url.path not in _RATE_LIMITED_PATHS:
            return await call_next(request)
        if not _rl._enforce_mode():
            return await call_next(request)
        ip = _rl.client_ip(request)
        if _rl.is_localhost(ip) or ip == "testclient":
            return await call_next(request)
        source = await _rl.extract_source(request)
        allowed, count, limit, retry_after = _rl.get_limiter().check(source, ip)
        if allowed:
            return await call_next(request)
        body = _rl.too_many_requests_payload(
            count=count, limit=limit, source=source, ip=ip,
        )
        return JSONResponse(
            body,
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )


app.add_middleware(NotifyRateLimitMiddleware)


# Short alias for the most common error-response declaration.
_ERR_400 = {"model": ErrorResponse, "description": "Bad request (validation or shape error)."}
_ERR_403 = {"model": ErrorResponse, "description": "Forbidden (policy refused; not an auth failure)."}
_ERR_404 = {"model": ErrorResponse, "description": "Resource not found."}
_ERR_409 = {"model": ErrorResponse, "description": "State conflict."}


# ---------- M49.1 — request-validation exception handler ----------------
#
# The legacy `POST /notify` returned `{ok: false, error: "bad payload: ...",
# hint: "..."}` with status 400 on bad shape. With M49.1 the handler now
# declares a Pydantic body (`req: NotificationRequest`) so the schema lands
# in `components/schemas` — but FastAPI's default for body-validation
# failures is a 422 with a different envelope, which would break the
# legacy contract (and the tests). We intercept RequestValidationError for
# /notify ONLY and map it back to the old 400 + hint shape. Every other
# route keeps FastAPI's default 422 behaviour.

@app.exception_handler(RequestValidationError)
async def _notify_validation_handler(request: Request, exc: RequestValidationError):
    """Map body-validation failures on `POST /notify` back to the pre-M49.1
    `{ok: false, error, hint}` shape so the HA integration + existing
    callers + tests don't break. The sibling routes (/notify/quiet,
    /notify/batch_summary_llm, /notify/intro_pool_mode) and every other
    route keep FastAPI's default 422 envelope — M49.1 explicitly wants
    those to surface invalid bodies through the schema layer rather than
    via custom 400 envelopes."""
    from fastapi.exception_handlers import request_validation_exception_handler
    if request.url.path != "/notify":
        return await request_validation_exception_handler(request, exc)
    return JSONResponse(
        {"ok": False,
         "error": f"bad payload: {exc.errors()}",
         "hint": "Expected {message: str, title?: str, urgency?: low|medium|high|critical}"},
        status_code=400,
    )


# ---------- helpers -------------------------------------------------------

# Tabless shell: no operational top-nav tabs. Home is Operating Mode (/glance).
# Everything else is overview strip (always-on), mode specifics, topbar icons
# (diary / settings), or SETTINGS_NAV sections. NAV_GROUPS kept empty for
# back-compat with templates/tests that iterate it.
NAV_GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    ("", []),
]
HOME_SLUG = "glance"
HOME_LABEL = "Operating Mode"
# Explicit simple-live pages (not derived from empty NAV_GROUPS).
from . import live_template_policy as _ltp
SIMPLE_LIVE_SLUGS = {HOME_SLUG}
_ltp.SIMPLE_LIVE_SLUGS = SIMPLE_LIVE_SLUGS  # populate to avoid circular in policy

# Import-time structural gate: delegate entirely to contract (via policy.violations)
_tmpl_dir = HERE / "templates"
for _slug in sorted(list(SIMPLE_LIVE_SLUGS) + ["behavior"]):
    _p = _tmpl_dir / f"{_slug}.html"
    if _p.exists():
        _txt = _p.read_text(encoding="utf-8")
        _viols = _ltp.violations(_slug, _txt)
        if _viols:
            raise RuntimeError(f"live_template_policy violation in {_slug}.html: {_viols}")

# _enforce_simple_page: membership + dev-time re-validation using the policy.
# The import-time gate is the hard guarantee; this provides belt-and-braces + sets the ctx flag (used in base.html).
def _enforce_simple_page(page: str):
    if page in SIMPLE_LIVE_SLUGS:
        # runtime re-check (non-fatal in prod but surfaces during tests/dev)
        try:
            _p = HERE / "templates" / f"{page}.html"
            if _p.exists():
                _v = _ltp.violations(page, _p.read_text(encoding="utf-8"))
                if _v:
                    log.warning("live page %s has policy violations at render: %s", page, _v)
        except Exception:
            pass
    return page in SIMPLE_LIVE_SLUGS
NAV = [item for _, items in NAV_GROUPS for item in items]

# Settings-area sections (gear ⚙). Includes ambient Signals (was a live tab).
SETTINGS_NAV: list[tuple[str, list[tuple[str, str]]]] = [
    ("CORE", [
        ("settings", "Core"),
        ("signals", "Signals"),
    ]),
    ("IDENTITY", [
        ("personas", "Personas"),
        ("wake_words", "Wake words"),
        ("credentials", "Credentials"),
        ("backends", "Backends"),
        ("voice", "Voice (WIP)"),
        ("animation_audio", "Animation audio"),
        ("prompts", "Prompts"),
    ]),
    ("EXTEND", [
        ("tools", "Tools"),
        ("skills", "Skills"),
        ("agents", "Agents"),
        ("mcp_bridges", "MCP Bridges"),
        ("integrations", "Integrations"),
    ]),
]
SETTINGS_SLUGS = {slug for _, items in SETTINGS_NAV for slug, _ in items}


def _page_label(slug: str) -> str:
    """Human label for a page slug (e.g. glance → Operating Mode)."""
    if slug == HOME_SLUG:
        return HOME_LABEL
    for _, items in NAV_GROUPS:
        for s, lab in items:
            if s == slug:
                return lab
    for _, items in SETTINGS_NAV:
        for s, lab in items:
            if s == slug:
                return lab
    return slug.replace("_", " ").title()


def _overview_chrome_defaults() -> dict:
    """Context for the persistent overview strip in base.html (every page).

    Best-effort: routing board + personas/armed never 500 a page render.
    """
    out: dict = {
        "routing": [],
        "routing_note": "configured route; not a health check",
        "personas": [],
        "armed": set(),
    }
    try:
        from .routers.routing import ROUTING_NOTE, build_routing_board
        out["routing"] = build_routing_board()
        out["routing_note"] = ROUTING_NOTE
    except Exception:
        log.debug("overview chrome: routing board failed", exc_info=True)
    try:
        from reachy_subconscious_expression_app.identity.personas import list_personas
        out["personas"] = list_personas()
    except Exception:
        log.debug("overview chrome: personas failed", exc_info=True)
    try:
        from reachy_subconscious_expression_app.guardian.orchestrator import (
            resolve_wake_models,
        )
        out["armed"] = set(resolve_wake_models())
    except Exception:
        log.debug("overview chrome: armed wake models failed", exc_info=True)
    return out


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    ctx.setdefault("nav", NAV)
    ctx.setdefault("nav_groups", NAV_GROUPS)
    ctx.setdefault("page", template)
    ctx.setdefault("page_label", _page_label(ctx["page"]))
    ctx.setdefault("settings_nav", SETTINGS_NAV)
    ctx.setdefault("in_settings", ctx["page"] in SETTINGS_SLUGS)
    ctx.setdefault("is_simple_live", _enforce_simple_page(template))
    try:
        from ..core.service_tracker import ServiceTracker
        ctx.setdefault("active_stack", ServiceTracker.get().get_summary().get("active_stack", {}))
    except Exception:
        ctx.setdefault("active_stack", {})
    # M94 — the top-bar capture thumbnail lives in base.html (every page), so
    # its registry toggles ride along with every render. Read at request time
    # (two tiny file reads) so a Settings flip shows up on the next page load
    # without a restart — same liveness contract as the M92 hud_2d gate.
    from . import topbar_thumb as _tt
    ctx.setdefault("topbar_thumb", _tt.enabled())
    ctx.setdefault("topbar_thumb_prefer_cv", _tt.prefer_cv())
    # Persistent overview strip (base.html) needs routing / personas / armed
    # on every page, not only the retired /overview tab.
    for k, v in _overview_chrome_defaults().items():
        ctx.setdefault(k, v)
    # Glance Operating Mode: avoid Jinja tojson TypeError if a route omits these.
    if template == "glance":
        ctx.setdefault("initial_mode", "active")
        ctx.setdefault("mode_pinned", False)
        ctx.setdefault("initial_live_mode", None)
        ctx.setdefault("catalog", {
            "dances": [], "emotions": [], "audio_pick_filter": "all",
            "degraded": True, "counts": {},
        })
    return TEMPLATES.TemplateResponse(request, f"{template}.html", ctx)


# ---------- routes --------------------------------------------------------
#
# Every route was extracted into the `webui.routers` package in M53 (PURE
# re-org). They are attached to `app` via `routers.register_all(app)` at the
# bottom of this module, after every shared helper/constant they reference is
# defined. The `_state_*` aggregator helpers (heavily monkeypatched by
# tests), the `StateResponse`/`TranscriptResponse` models, the landing
# endpoint, the OpenAPI override, the request-validation exception handler,
# and the guard-stream privacy gate stay defined here; the route handlers in
# `webui.routers` reach them through this module.


# M49.1 — `_NotificationClassification` is referenced by `_custom_openapi`
# (below) to inject the schema into components/schemas, so it stays imported
# here. The /notify-family *request* models (NotificationRequest, QuietRequest,
# …) moved with their routes into `webui.routers.notifications` (M53).
from reachy_subconscious_expression_app.notifications import (  # noqa: E402
    NotificationClassification as _NotificationClassification,
)


# ---- M20.8 — quiet-mode response builder --------------------------------
# The /notify/quiet routes moved to webui.routers.notifications (M53); this
# payload builder STAYS here because _state_quiet (the /state aggregator)
# also calls it. The notifications router calls it back via the server module.

def _quiet_status_payload() -> dict:
    """Build the GET /notify/quiet response body. Shared between the GET
    endpoint and the POST/DELETE return values so the UI sees a consistent
    shape."""
    from datetime import datetime, timezone
    from reachy_subconscious_expression_app.notifications import (
        quiet_mode_active,
        quiet_mode_until,
    )
    until = quiet_mode_until()
    active = quiet_mode_active()
    if until is None:
        return {
            "active": False, "until": None,
            "until_iso": None, "seconds_remaining": None,
        }
    iso = datetime.fromtimestamp(until, tz=timezone.utc).isoformat()
    remaining = max(0, int(round(until - time.time())))
    return {
        "active": bool(active),
        "until": until,
        "until_iso": iso,
        "seconds_remaining": remaining,
    }


# ---- M20.9 — LLM-summarised batch response builder ----------------------
# Routes moved to webui.routers.notifications (M53); builder stays here.

def _batch_summary_llm_payload() -> dict:
    """Build the GET /notify/batch_summary_llm response body. The `source`
    field tells the UI whether the active state comes from an explicit file
    write ("file") or from the default ("default"). The drainer always
    reads through `batch_summary_llm_active()` regardless."""
    from reachy_subconscious_expression_app.notifications import (
        batch_summary_llm_active,
        BATCH_SUMMARY_LLM_FILE,
    )
    return {
        "active": batch_summary_llm_active(),
        "source": "file" if BATCH_SUMMARY_LLM_FILE.exists() else "default",
    }


# ---- M20.10 — intro attention pool response builder ---------------------
# Routes moved to webui.routers.notifications (M53); builder stays here.

def _intro_pool_mode_payload() -> dict:
    """Build the GET /notify/intro_pool_mode response body. `source` tells
    the UI whether the active state comes from an explicit override file
    ("file") or the default ("default")."""
    from reachy_subconscious_expression_app.notifications import (
        intro_pool_mode_active,
        INTRO_POOL_MODES,
        INTRO_POOL_MODE_FILE,
        DEFAULT_INTRO_POOL_MODE,
    )
    return {
        "mode": intro_pool_mode_active(),
        "modes": list(INTRO_POOL_MODES),
        "default": DEFAULT_INTRO_POOL_MODE,
        "source": "file" if INTRO_POOL_MODE_FILE.exists() else "default",
    }


# ---------- M49.3 — GET /api self-describing landing endpoint -----------
#
# Defined in webui/landing.py to keep server.py from sprawling; registered
# here so it lives near the other top-level routes in the router table.
# Uses the module-level `_STARTED_AT` captured at import time so reloads /
# hot restarts reset the uptime counter as users expect.

from . import landing as _landing  # noqa: E402  (intentional placement)
_landing.register_landing(app, started_at=_STARTED_AT)


# ---------- M49.4 — GET /state aggregator --------------------------------
#
# One-call introspection of the three-thread architecture. Previously a UI
# had to hit /personas/current + /notify/quiet + /notify/intro_pool_mode +
# the WebSocket + /tmp scrapes to learn what was going on; this collapses
# all of that into one HTTP GET that returns a stable, documented shape.
#
# Design rule: a failing sub-block returns NULL for that block, never 500
# for the whole call. The aggregator is the single most important
# introspection surface for clients (and for "is the robot alive?" alerts);
# it must never go silent because one optional file is missing.

# Freshness windows for liveness probes. The motor service writes its state
# file every tick (POLL_INTERVAL_S = 0.1s in subconscious/service.py); a 60s
# window is generous but catches a hung loop. The conv-app heartbeat ages
# at the same 30s threshold the completion_handler uses (CONV_ALIVE_MAX_AGE_S),
# so /state and the agent router agree on what "conv alive" means.
_MOTOR_STATE_FRESH_S = 60.0
_CONV_ALIVE_FRESH_S = 30.0

# M50.3 — ambient-noise + auto-quiet history file paths. Both are produced
# by other agents (M50.1 = ambient sensor, M50.2 = auto-quiet controller);
# this aggregator only reads them. Ambient noise via path_for (ephemeral
# registry); auto-quiet history is XDG-persistent (not in registry).
_AUTO_QUIET_HISTORY_FILE_DEFAULT = "/tmp/reachy-auto-quiet-history.jsonl"
_AUTO_QUIET_HISTORY_TAIL = 10  # /state surfaces only the last N entries


class _StateSubconscious(BaseModel):
    alive: bool
    tick_interval_s: float
    queue_depth: int
    current_primitive: str | None
    kind: str | None
    started_at: float | None
    duration_s: float | None
    completed_count: int
    # None = unknown (no fresh motor-state record and the daemon could not
    # be asked) — never guess "at rest".
    motors_at_rest: bool | None
    motors_rest_source: str | None = None  # "daemon" | "file" | None
    holding_for_silence: bool | None  # M47 future; null until wired


class _StateConscious(BaseModel):
    alive: bool
    last_heartbeat_ts: float | None
    session_id: str | None


class _StateGuardian(BaseModel):
    state: str  # SLEEPING / IDLE / LISTENING / unknown
    wake_word_armed: bool | None  # null when the guardian file is missing
    # Issue #68: the same fields the 1 Hz /ws/state push already carries, so a
    # one-shot GET /state client (the /workspace Inspector) can show them too.
    # Additive + optional; same family-tier auth as the rest of /state.
    online: bool | None = None
    liveness: str | None = None
    updated_at: float | None = None
    guard_mode_engaged: bool = False
    sleep_locked: bool = False
    timed_sleep_remaining_s: int | None = None
    motor_estop: bool = False
    # How the robot last left SLEEPING (noise / wake_word / wave / web_ui /
    # schedule / boot). None when never woken this run or the file is old.
    wake_origin: str | None = None
    # Seconds since the last face/person. None when vision is down or never ran.
    person_absent_s: float | None = None


class _StateConvBackend(BaseModel):
    """M59.3 — which realtime API the conversation app is using.

    Populated from ``live_contracts.read_conv_backend()`` (written by the
    conv app); ``None`` for the whole sub-block when the file is missing.
    """

    backend: str
    display: str | None
    model: str | None
    connection_mode: str | None


class _StateTranscriptEvent(BaseModel):
    """M59.2 — one heard-utterance + its LLM categorisation, as surfaced
    in the compact recent slice inside /state. Mirrors the
    ``live_contracts.read_transcript_events`` row shape."""

    ts: float | None
    role: str | None
    text: str | None
    intent: str | None
    primitives: list[str]
    intensity: float | None
    model: str | None
    latency_s: float | None
    announce_text: str | None


class _StateMood(BaseModel):
    valence: float
    arousal: float
    engagement: float
    last_decay_at: float | None
    # M27.1 — derived fields (same mapping the WS push carries) so the
    # Signals mood card can paint the full card from GET /state on first
    # load instead of waiting for the next ~1 Hz WS tick.
    top_categories: list[str] = []
    candidate_primitives: list[str] = []
    # M66 — recency-decayed selection weights, parallel to
    # candidate_primitives (1.0 = fresh, lower = recently/frequently played).
    candidate_weights: list[float] = []


class _StateQueue(BaseModel):
    backend: str  # "jsonl" | "mqtt"
    pending: int
    delivered_count: int | None
    urgent_pending: int


class _StateQuiet(BaseModel):
    active: bool
    until: float | None
    seconds_remaining: int | None


class _StatePersona(BaseModel):
    id: str
    name: str


class _StateAmbientNoise(BaseModel):
    """M50.3 — live ambient-noise snapshot read from the M50.1 file.

    Fields mirror the M50.1 publisher contract documented in
    ``wakewords/ambient_noise.py``:

    * ``rms_now``: most recent ~500 ms RMS (0.0–1.0). ``None`` when
      suppressed (mic owned by the conv app).
    * ``rms_5min_avg`` / ``rms_30min_avg``: rolling means the auto-quiet
      controller uses to decide sustained-loud triggers.
    * ``classification``: one of silent / quiet / normal / loud / very_loud.
    * ``suppressed``: ``true`` while the conv-app owns the mic — the
      Signals tab renders "muted: conv active" instead of stale numbers.
    * ``thresholds``: the {silent, quiet, normal, loud} cut-points so the
      UI can draw the right tick marks even after env retuning.
    * ``ts``: publisher's epoch timestamp at the snapshot.
    * ``samples_n``: total RMS slots stored since the publisher started —
      a "warmup" indicator (low sample counts mean averages are noisy).
    """

    ts: float | None
    rms_now: float | None
    rms_5min_avg: float | None
    rms_30min_avg: float | None
    classification: str  # silent | quiet | normal | loud | very_loud
    suppressed: bool
    samples_n: int | None
    thresholds: dict[str, float] | None


class _StateAutoQuietEntry(BaseModel):
    ts: float
    rms_avg_at_trigger: float
    duration_s: float
    classification: str


class _StateRoverCharge(BaseModel):
    state: str
    locked: bool
    message: str


class StateResponse(BaseModel):
    """M49.4 — aggregated live system state.

    One call instead of 5+ separate GETs. Surfaces the three-thread
    architecture the project name promises but the URL tree previously hid
    (subconscious, conscious, guardian — plus mood, notification queue,
    quiet-mode, persona, voice, model).

    Sub-block isolation: if any sub-helper raises, that block is `null`
    instead of taking the whole response down. Clients can rely on
    top-level keys always being present.
    """

    ts: str
    subconscious: _StateSubconscious | None
    conscious: _StateConscious | None
    guardian: _StateGuardian | None
    mood: _StateMood | None
    queue: _StateQueue | None
    quiet_mode: _StateQuiet | None
    intro_pool_mode: str | None
    current_persona: _StatePersona | None
    current_voice_engine: str | None
    current_model_id: str | None
    # M50.3 — ambient noise + auto-quiet history sub-blocks. Both default
    # to None / [] when their producer file is missing so the Signals tab
    # can degrade gracefully (no sub-block → "sensor offline" hint).
    ambient_noise: _StateAmbientNoise | None
    auto_quiet_history: list[_StateAutoQuietEntry]
    # M59 — live conversation-pipeline sub-blocks. `conv_backend` is the
    # realtime-API identity; `transcript` is a compact tail of the
    # heard-text + categorisation feed (full feed lives on GET /transcript).
    # Both degrade to None / [] when their producer file is missing.
    conv_backend: _StateConvBackend | None
    transcript: list[_StateTranscriptEvent]
    # Dual-audio status (announcement TTS gate + animation pick filter).
    audio: dict | None
    processing_scope: str | None
    processing_plan: dict | None
    think_cue: dict | None
    voice_path: str | None
    rover_charge: _StateRoverCharge | None = None


# M59.2 — how many recent transcript rows /state inlines. The full feed
# (with since_s / limit query params) lives on GET /transcript.
_STATE_TRANSCRIPT_TAIL = 10


# Daemon motor-mode cross-check cache: /state is polled every WS tick, so the
# localhost daemon is asked at most once per window.
_DAEMON_MODE_CACHE_S = 2.0
_daemon_mode_cache: dict = {"ts": 0.0, "mode": None}


def _cached_daemon_motor_mode() -> str | None:
    from reachy_subconscious_expression_app.core import daemon_motors
    now = time.monotonic()
    if now - float(_daemon_mode_cache["ts"]) < _DAEMON_MODE_CACHE_S:
        return _daemon_mode_cache["mode"]
    mode = daemon_motors.motor_mode(timeout_s=0.5)
    _daemon_mode_cache.update(ts=now, mode=mode)
    return mode


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False


def _motors_rest_state(record: dict | None) -> tuple[bool | None, str | None]:
    """``(motors_at_rest, source)`` for /state + /glance.

    The daemon's live motor mode wins when reachable. Otherwise the
    motor-state file is trusted only when it plausibly describes the live
    motors: present, from this boot, and (when it names one) written by a
    still-running process. A missing / previous-boot / dead-writer record is
    UNKNOWN (None) — after a reboot the daemon energises the motors on start,
    so the old "missing file → at rest" default lied while the robot whined.
    """
    from reachy_subconscious_expression_app.core import daemon_motors
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    at_rest = daemon_motors.at_rest_from_mode(_cached_daemon_motor_mode())
    if at_rest is not None:
        return at_rest, "daemon"
    if not isinstance(record, dict) or "motors_at_rest" not in record:
        return None, None
    bid = record.get("boot_id")
    if bid is not None and ms._BOOT_ID is not None and bid != ms._BOOT_ID:
        return None, None
    pid = record.get("pid")
    if pid is not None and not _pid_alive(pid):
        return None, None
    val = record.get("motors_at_rest")
    if not isinstance(val, bool):
        return None, None
    return val, "file"


def _state_subconscious() -> dict:
    """Liveness + current-primitive snapshot from the motor state file.

    `alive` = motor-state file mtime within _MOTOR_STATE_FRESH_S. This is
    the same file the Signals tab reads, so the indicator agrees with what
    a human sees in the WebUI.
    """
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )
    path = ms.state_file()
    alive = False
    if path.exists():
        try:
            age = time.time() - path.stat().st_mtime
            alive = age <= _MOTOR_STATE_FRESH_S
        except OSError:
            alive = False
    raw = ms.read_state(path)
    state = raw or ms._empty_state()
    at_rest, rest_source = _motors_rest_state(raw)
    return {
        "alive": alive,
        "tick_interval_s": float(SubconsciousService.POLL_INTERVAL_S),
        "queue_depth": int(state.get("queue_depth") or 0),
        "current_primitive": state.get("current_primitive"),
        "kind": state.get("kind"),
        "started_at": state.get("started_at"),
        "duration_s": state.get("duration_s"),
        "completed_count": int(state.get("completed_count") or 0),
        "motors_at_rest": at_rest,
        "motors_rest_source": rest_source,
        "holding_for_silence": None,  # M47 hook; null until wired
    }


def _state_conscious() -> dict:
    """Conv-app liveness from the heartbeat file the completion handler
    uses to decide LLM-inject vs notify routing. Same path + same window so
    the two pieces of code agree on "alive"."""
    from reachy_subconscious_expression_app.agents.completion_handler import (
        CONV_ALIVE_FILE,
    )
    alive = False
    last_ts: float | None = None
    session_id: str | None = None
    if CONV_ALIVE_FILE.exists():
        try:
            last_ts = CONV_ALIVE_FILE.stat().st_mtime
            alive = (time.time() - last_ts) <= _CONV_ALIVE_FRESH_S
        except OSError:
            pass
        # Best-effort: if the conv app drops a session id into the file,
        # surface it. Today the file is empty/timestamp-only, so this stays
        # None — but the contract is forward-compatible.
        try:
            txt = CONV_ALIVE_FILE.read_text().strip()
            if txt and len(txt) < 200:
                session_id = txt
        except OSError:
            pass
    return {
        "alive": alive,
        "last_heartbeat_ts": last_ts,
        "session_id": session_id,
    }


def _state_guardian() -> dict:
    """M59.1 — read the guardian's live lifecycle state from the
    ``live_contracts`` file the guardian/body service publishes.

    Returns the real ``state`` (SLEEPING / IDLE / LISTENING / THINKING /
    SPEAKING / MUTED) and ``wake_word_armed`` flag. When the file is
    missing (guardian not running / not yet writing) we fall back to
    ``{"state": "unknown", "wake_word_armed": null}`` rather than guessing,
    so the Signals badge can render an "offline" state.
    """
    snap = live_contracts.read_guardian_state()
    # Issue #56 (C6): a crashed / stopped guardian leaves its last state on
    # disk. Without a fresh heartbeat report "unknown" (the UI's offline copy)
    # rather than painting the last Active/IDLE forever.
    liveness = live_contracts.guardian_state_liveness(snap)
    if not isinstance(snap, dict) or liveness != "online":
        out = {"state": "unknown", "wake_word_armed": None,
               "guard_mode_engaged": False, "sleep_locked": False,
               "online": False, "liveness": liveness}
        if isinstance(snap, dict) and snap.get("state"):
            out["last_state"] = str(snap.get("state"))
            out["updated_at"] = snap.get("updated_at")
        return out
    state = snap.get("state")
    armed = snap.get("wake_word_armed")
    timed_remaining = None
    if state == "SLEEPING" and snap.get("sleep_locked") is True:
        from ..behaviours import timed_sleep
        timed_remaining = timed_sleep.remaining_seconds()
    return {
        "online": True,
        "liveness": liveness,
        "updated_at": snap.get("updated_at"),
        "state": str(state) if state else "unknown",
        "wake_word_armed": bool(armed) if armed is not None else None,
        # Needed by Operating Mode so WS/state can keep Guard liveMode/stream
        # in sync (without this, clients only see IDLE and hide the stream).
        "guard_mode_engaged": bool(snap.get("guard_mode_engaged") is True),
        # Sleep lock (docs/SLEEP_LOCK.md): asleep until a deliberate wake.
        "sleep_locked": bool(snap.get("sleep_locked") is True),
        "timed_sleep_remaining_s": timed_remaining,
        # Issue #54: operator e-stop latch (cleared only by enable_motors).
        "motor_estop": bool(snap.get("motor_estop") is True),
        "wake_origin": (str(snap["wake_origin"])
                        if snap.get("wake_origin") else None),
        "person_absent_s": (
            float(snap["person_absent_s"])
            if snap.get("person_absent_s") is not None else None),
    }


def _state_conv_backend() -> dict | None:
    """M59.3 — realtime-API identity of the conversation app, read from
    ``live_contracts.read_conv_backend()``. None when the file is missing
    (conv app offline) so the whole sub-block degrades gracefully."""
    snap = live_contracts.read_conv_backend()
    if not isinstance(snap, dict):
        return None
    backend = snap.get("backend")
    if not backend:
        return None
    return {
        "backend": str(backend),
        "display": (str(snap["display"]) if snap.get("display") else None),
        "model": (str(snap["model"]) if snap.get("model") else None),
        "connection_mode": (
            str(snap["connection_mode"]) if snap.get("connection_mode") else None
        ),
    }


def _normalise_transcript_event(ev: dict) -> dict:
    """Coerce one ``read_transcript_events`` row into the
    ``_StateTranscriptEvent`` shape (defensive against partial rows)."""
    prims = ev.get("primitives")
    return {
        "ts": float(ev["ts"]) if isinstance(ev.get("ts"), (int, float)) else None,
        "role": str(ev["role"]) if ev.get("role") else None,
        "text": str(ev["text"]) if ev.get("text") is not None else None,
        "intent": str(ev["intent"]) if ev.get("intent") else None,
        "primitives": [str(p) for p in prims] if isinstance(prims, list) else [],
        "intensity": (
            float(ev["intensity"])
            if isinstance(ev.get("intensity"), (int, float)) else None
        ),
        "model": str(ev["model"]) if ev.get("model") else None,
        "latency_s": (
            float(ev["latency_s"])
            if isinstance(ev.get("latency_s"), (int, float)) else None
        ),
        "announce_text": (
            str(ev["announce_text"]) if ev.get("announce_text") else None
        ),
    }


def _state_transcript() -> list[dict]:
    """M59.2 — compact tail of the transcript feed for the /state inline
    slice. Most-recent `_STATE_TRANSCRIPT_TAIL` events, oldest→newest."""
    events = live_contracts.read_transcript_events(limit=_STATE_TRANSCRIPT_TAIL)
    return [_normalise_transcript_event(e) for e in events]


def _mood_derived(axes) -> dict:
    """Derive `top_categories` + `candidate_primitives` for a MoodAxes.

    Mirrors the mapping `signals_snapshot()` (state_source.py) attaches to
    the WS-pushed mood block so the GET /state mood payload is shape-
    compatible with `wsState.signals.mood`. That symmetry is what lets the
    Signals mood card seed itself fully from one `GET /state` on first
    paint (M27.1) instead of looking half-empty until the next WS tick.
    Best-effort: a failure in the tag tables degrades to empty lists, never
    a 500 on /state."""
    try:
        from reachy_subconscious_expression_app.expression.primitive_tags import (
            categories_for_mood, pool_for_mood,
        )
        from .state_source import _recency_weights
        # categories_for_mood returns a list of category-name strings
        # (the `Category` literal type), so no `.name` projection here.
        candidates = list(pool_for_mood(axes, top_n=3)[:12])
        return {
            "top_categories": list(categories_for_mood(axes, top_n=3)),
            "candidate_primitives": candidates,
            # M66 — recency-decayed weights, parallel list (see state_source).
            "candidate_weights": _recency_weights(candidates),
        }
    except Exception:
        return {"top_categories": [], "candidate_primitives": [],
                "candidate_weights": []}


def _state_mood() -> dict:
    """Live mood snapshot. If the singleton isn't initialised in this
    process (common for the sidecar WebUI), fall back to the documented
    baseline rather than constructing one — instantiating MoodState reads
    disk and would change observable behavior on every /state call.

    M27.1 — also carries `top_categories` + `candidate_primitives` (same
    derivation the WS push uses) so the Signals mood card can paint the
    full card from this block on first load."""
    from reachy_subconscious_expression_app.expression import mood_state as ms
    if ms._DEFAULT is None:
        baseline = ms.BASELINE
        return {
            "valence": float(baseline.valence),
            "arousal": float(baseline.arousal),
            "engagement": float(baseline.engagement),
            "last_decay_at": None,
            **_mood_derived(baseline),
        }
    snap = ms._DEFAULT.snapshot()
    last_decay_at = getattr(ms._DEFAULT, "_last_decay_ts", None)
    return {
        "valence": float(snap.valence),
        "arousal": float(snap.arousal),
        "engagement": float(snap.engagement),
        "last_decay_at": last_decay_at,
        **_mood_derived(snap),
    }


def _state_queue() -> dict:
    """Notification-queue stats. Backend = `"jsonl"` unless MQTT was picked
    at startup. `urgent_pending` counts the still-pending high/critical
    items the drainer will retry until the user ACKs them."""
    from reachy_subconscious_expression_app.notifications import (
        default_queue, NotificationQueue,
    )
    from reachy_subconscious_expression_app.notifications.models import effective_urgency
    q = default_queue()
    backend = "jsonl" if isinstance(q, NotificationQueue) else "mqtt"
    stats = q.stats()
    pending = int(stats.get("pending") or 0)
    delivered = stats.get("delivered")
    delivered_count = int(delivered) if isinstance(delivered, int) else None
    urgent_pending = 0
    try:
        for item in q.peek_undelivered():
            cls_d = item.classified if isinstance(item.classified, dict) else None
            urg = effective_urgency(
                (item.request or {}).get("urgency"),
                (cls_d or {}).get("urgency"),
            )
            if urg in ("high", "critical"):
                urgent_pending += 1
    except Exception:
        urgent_pending = 0
    return {
        "backend": backend,
        "pending": pending,
        "delivered_count": delivered_count,
        "urgent_pending": urgent_pending,
    }


def _state_quiet() -> dict:
    """M20.8 quiet-mode block — shrunk to the three fields the aggregator
    promises (active / until / seconds_remaining); the long-form `until_iso`
    stays on the dedicated /notify/quiet endpoint."""
    payload = _quiet_status_payload()
    return {
        "active": bool(payload.get("active")),
        "until": payload.get("until"),
        "seconds_remaining": payload.get("seconds_remaining"),
    }


def _state_intro_pool_mode() -> str:
    from reachy_subconscious_expression_app.notifications import (
        intro_pool_mode_active,
    )
    return str(intro_pool_mode_active())


def _state_persona() -> dict:
    from reachy_subconscious_expression_app.identity.personas import current_persona
    p = current_persona()
    return {"id": p.id, "name": p.name}


def _state_voice_engine() -> str | None:
    """Just the engine id (e.g. "piper"). The full selection lives on /voice."""
    from reachy_subconscious_expression_app.tts import engines as tts
    sel = tts.current_selection()
    if isinstance(sel, dict):
        return sel.get("engine_id") or sel.get("engine") or sel.get("id")
    return None


def _state_audio() -> dict:
    """Announcement TTS + animation pick-filter for Live chrome / Overview."""
    from .audio_status import build_audio_status
    return build_audio_status()


def _state_processing_scope() -> str:
    from reachy_subconscious_expression_app.core.processing_scope import current
    return current()


def _state_processing_plan() -> dict:
    from reachy_subconscious_expression_app.core.processing_scope import plans
    return plans()


def _state_voice_path() -> str:
    from reachy_subconscious_expression_app.core.live_contracts import (
        published_voice_path,
    )
    return published_voice_path()


def _state_think_cue() -> dict:
    """Per-scope thinking-cue modes plus the live scope and in-flight flag."""
    from reachy_subconscious_expression_app.expression import think_cue
    view = think_cue.settings_view()
    view["active"] = think_cue.is_active()
    return view


def _state_camera_stream() -> dict:
    """Persistent camera/RTSP toggle for the HUD Stream button."""
    from reachy_subconscious_expression_app.behaviours import camera_stream
    return camera_stream.status()


def _state_model_id() -> str | None:
    from reachy_subconscious_expression_app.llm import llm_models
    return llm_models.read_current_model()


def _ambient_noise_file() -> Path:
    """Env-overridable for tests and for keeping the M50.1 producer + this
    reader in lockstep. Default mirrors the spec'd /tmp path."""
    return path_for("ambient_noise")


def _auto_quiet_history_file() -> Path:
    """Env-overridable; the M50.2 controller writes here, this reader
    tails the last N lines. Coordinated via the
    `REACHY_AUTO_QUIET_HISTORY_FILE` env var so producer + reader stay
    in sync without a code import."""
    return Path(os.environ.get(
        "REACHY_AUTO_QUIET_HISTORY_FILE", _AUTO_QUIET_HISTORY_FILE_DEFAULT,
    ))


def _state_ambient_noise() -> dict | None:
    """Live ambient-noise snapshot from the M50.1 file. Returns None when
    the file is missing (sensor offline) — the aggregator preserves the
    `ambient_noise` key but leaves it null so the UI can render an
    "offline" state without crashing. Malformed JSON also degrades to
    None rather than raising, so a half-written file mid-rotation never
    takes /state down."""
    path = _ambient_noise_file()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None

    def _as_float(key: str) -> float | None:
        v = raw.get(key)
        return float(v) if isinstance(v, (int, float)) else None

    return {
        "ts": _as_float("ts"),
        "rms_now": _as_float("rms_now"),
        "rms_5min_avg": _as_float("rms_5min_avg"),
        "rms_30min_avg": _as_float("rms_30min_avg"),
        "classification": str(raw.get("classification") or "silent"),
        "suppressed": bool(raw.get("suppressed", False)),
        "samples_n": (
            int(raw["samples_n"])
            if isinstance(raw.get("samples_n"), int) else None
        ),
        "thresholds": (
            raw["thresholds"]
            if isinstance(raw.get("thresholds"), dict) else None
        ),
    }


def _state_auto_quiet_history() -> list[dict]:
    """Tail of the M50.2 auto-quiet activation log. Returns the last
    `_AUTO_QUIET_HISTORY_TAIL` entries, oldest-first within the slice so
    the UI can render newest-at-top with a simple `.reverse()`. Missing
    file → empty list (no activations yet); malformed lines are skipped
    individually rather than dropping the whole tail."""
    path = _auto_quiet_history_file()
    if not path.exists():
        return []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines[-_AUTO_QUIET_HISTORY_TAIL:]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        out.append({
            "ts": float(row.get("ts") or 0.0),
            "rms_avg_at_trigger": float(row.get("rms_avg_at_trigger") or 0.0),
            "duration_s": float(row.get("duration_s") or 0.0),
            "classification": str(row.get("classification") or "loud"),
        })
    return out


def _safe(fn, *, default=None):
    """Sub-block isolation primitive. Logs the exception (so failures are
    visible) but returns `default` instead of raising — that's how the
    aggregator keeps returning 200 even when one piece is broken."""
    try:
        return fn()
    except Exception:
        log.exception("state: sub-block %s failed", fn.__name__)
        return default


# M53 — the /state aggregator route moved to webui.routers.state; the
# `_state_*` sub-block helpers above/below, `_safe`, and the response models
# DELIBERATELY stay here (tests monkeypatch `server._state_mood` etc. and
# read `server.StateResponse`). The router resolves them through this module
# at call time.

# ---------- M59.2 — transcript + categorisation feed ---------------------
#
# The GET /transcript route moved to webui.routers.state (M53); the response
# model stays here next to `_StateTranscriptEvent` (shared with
# StateResponse) and is captured by the router's register().

class TranscriptResponse(BaseModel):
    """Shape of GET /transcript."""
    model_id: str | None
    count: int
    events: list[_StateTranscriptEvent]


# ---------- M86: Guard-mode camera stream --------------------------------
#
# The guardian's "guard" posture (M86) publishes the live camera as a
# latest-JPEG file via ``live_contracts.write_camera_frame``. The WebUI
# re-streams it as MJPEG so the operator can watch the room — but ONLY
# while guard mode is engaged. The privacy gate is the whole point: the
# stream MUST refuse to emit a single byte unless
# ``read_guardian_state()["guard_mode_engaged"]`` is True, and an in-flight
# stream MUST die the instant guard mode is disengaged (re-checked every
# frame). Like the other live routes the WebUI is a sidecar: it only reads
# the file the guardian writes and never opens the camera itself.
#
# Auth tier: FAMILY, matching /sleep + /simulate/wake (same "operator in
# the room" trust model). The privacy gate above is independent of and in
# addition to the auth tier.
#
# M53 — the two route handlers (GET /guard/stream + GET /guard/status) moved
# to webui.routers.guard_stream, but the privacy gate (`_guard_mode_engaged`),
# the frame generator, and `_GUARD_STREAM_BOUNDARY` DELIBERATELY stay here:
# the test suite reads `server._GUARD_STREAM_BOUNDARY` and patches
# `server.live_contracts.<fn>` (which these read), so they must remain
# attributes of the server module. The router handlers call them via server.

# Multipart boundary token for the MJPEG stream. Arbitrary but must match
# the per-part boundary lines the generator emits.
_GUARD_STREAM_BOUNDARY = "reachyguardframe"
# Frame poll cadence — ~12 Hz. Bounded so the loop never busy-spins and the
# disengage re-check stays responsive (a disengage is noticed within one tick).
_GUARD_STREAM_POLL_S = 1.0 / 12.0


def _guard_mode_engaged() -> bool:
    """True iff the guardian has published ``guard_mode_engaged=True``.

    Best-effort cross-process read of the live guardian-state file via
    ``live_contracts.read_guardian_state``; a missing/corrupt file (guardian
    offline, or pre-M86 file) reads back as not-engaged so the privacy gate
    fails closed."""
    snap = live_contracts.read_live_guardian_state()
    return bool(
        isinstance(snap, dict)
        and snap.get("guard_mode_engaged") is True
        and snap.get("state") != "SLEEPING"
        and not snap.get("motor_estop")
    )


def _state_guard_frame() -> dict:
    """Newest guard gallery frame id + count, for the /ws/state live feed.

    Lets the Guard tab refresh its recent-frame strip the INSTANT the patrol
    saves a new frame (the id changes), instead of on a fixed polling timer.
    Best-effort cross-process read of the tmpfs gallery; an empty/unavailable
    gallery reads back ``{id: None, count: 0, engaged: ...}`` so the feed never
    breaks. ``id`` is the change signal the client watches; ``count`` lets it
    show totals without a second request."""
    from reachy_subconscious_expression_app.guard.gallery import GuardGallery
    from reachy_subconscious_expression_app.guard import panorama as _pano
    g = GuardGallery()
    entries = g.list_entries(limit=1)
    return {
        "id": _pano.newest_entry_id(entries),
        "count": g.count(),
        "engaged": _guard_mode_engaged(),
    }


def _guard_lockon() -> tuple[bool, str | None]:
    """Live (locked_on, tracked_label) from the guardian-state file.

    Best-effort cross-process read like :func:`_guard_mode_engaged`; a
    missing/corrupt or pre-lock-on file reads back as (False, None). The label
    is only surfaced when actually locked on so a stale label can never show as a
    live lock-on."""
    snap = live_contracts.read_live_guardian_state()
    if not isinstance(snap, dict) or snap.get("guard_locked_on") is not True:
        return False, None
    label = snap.get("guard_tracked_label")
    return True, (str(label) if label else None)


def _guard_position() -> tuple[float | None, float | None]:
    """Live (body_yaw, yaw_extent) in radians from the guardian-state file.

    Best-effort cross-process read; both are None when unknown (guardian offline,
    patrol not yet panned, or a pre-position state file) so the WebUI slider can
    fall back to a default range and hide the live marker until a real value
    arrives. Non-numeric values are treated as unknown."""
    snap = live_contracts.read_live_guardian_state()
    if not isinstance(snap, dict):
        return None, None

    def _num(key):
        v = snap.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    return _num("guard_body_yaw"), _num("guard_yaw_extent")


def _guard_frame_generator(*, boundary=None, poll_s=None, allowed=None):
    """Yield MJPEG multipart parts from the latest published camera frame.

    Re-reads ``guard_mode_engaged`` every iteration and BREAKS (ends the
    stream) the instant it goes false, so disengaging guard mode kills any
    in-flight stream. Frames come from ``live_contracts.read_camera_frame``;
    ``None`` (no frame yet) is skipped rather than emitted. Polls at
    ``_GUARD_STREAM_POLL_S`` (~12 Hz) and only emits a part when the frame
    bytes change, so a static frame isn't re-pushed every tick."""
    delimiter = f"--{boundary or _GUARD_STREAM_BOUNDARY}".encode("ascii")
    if poll_s is None:
        poll_s = _GUARD_STREAM_POLL_S
    if allowed is None:
        allowed = _guard_mode_engaged
    last: bytes | None = None
    while allowed():
        frame = live_contracts.read_camera_frame()
        if frame and frame != last:
            # The gate may have closed during the file read.
            if not allowed():
                break
            last = frame
            yield (
                delimiter + b"\r\n"
                + b"Content-Type: image/jpeg\r\n"
                + b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                + frame + b"\r\n"
            )
        time.sleep(poll_s)


# ---------- M49.1 — surface NotificationClassification in components/schemas
#
# `NotificationClassification` lives inside the optional `data.classified`
# dict on a `NotificationRequest`. Because `data` is typed `dict | None`,
# FastAPI's auto schema-discovery doesn't follow into it, so the class
# wouldn't otherwise appear in components/schemas — leaving agents that
# POST classifications with no source-of-truth schema to validate against.
# We override `app.openapi` to inject the model explicitly the first time
# /openapi.json is requested, and cache the result (same pattern FastAPI's
# own `get_openapi` uses).

def _custom_openapi():
    if app.openapi_schema is not None:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi
    schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    schema.setdefault("components", {}).setdefault("schemas", {})
    if "NotificationClassification" not in schema["components"]["schemas"]:
        # Pydantic emits a self-contained JSON schema; merge any nested $defs
        # into components so $ref resolution still works.
        nc_schema = _NotificationClassification.model_json_schema(
            ref_template="#/components/schemas/{model}",
        )
        nested = nc_schema.pop("$defs", {})
        for name, sub in nested.items():
            schema["components"]["schemas"].setdefault(name, sub)
        schema["components"]["schemas"]["NotificationClassification"] = nc_schema
    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi


# ---- M20.12 — per-notification LLM brief mode response builder ----------
#
# Mirrors the M20.9 batch_summary_llm shape. When ON (default), each
# notification's spoken text is rephrased by the expression LLM into a
# ≤140-char brief before TTS. The drainer reads `interpret_mode_active()`
# directly via the file-backed toggle; the routes are just the WebUI
# affordance. M53 — the GET/POST/DELETE routes moved to
# webui.routers.notifications; this builder stays here and is captured by the
# router's register() (it's the last server-side name the router needs, so
# register_all is called below, after this definition).

def _interpret_mode_payload() -> dict:
    """Build the GET /notify/interpret_mode response body. `source` tells
    the UI whether the active state comes from an explicit file write
    ("file") or from the default ("default"). The drainer always reads
    through `interpret_mode_active()` regardless."""
    from reachy_subconscious_expression_app.notifications import (
        interpret_mode_active,
        INTERPRET_MODE_FILE,
    )
    return {
        "active": interpret_mode_active(),
        "source": "file" if INTERPRET_MODE_FILE.exists() else "default",
    }


# ---------- M53 — assemble the extracted routers -------------------------
#
# Every route group (the landing endpoint excepted — it is registered above
# at import time) was extracted into webui.routers.* (PURE re-org, ZERO
# behaviour change). They are attached here, at the very bottom of the
# module, so each router's register() resolves the fully-initialised
# `server` module and every shared helper/constant it captures
# (`_render`, `_FAMILY`/`_ADMIN`, the four `_*_payload` builders, the
# `_state_*` aggregator helpers, `_safe`, `StateResponse` /
# `TranscriptResponse`, `_guard_mode_engaged`, `_GUARD_STREAM_BOUNDARY`, …)
# already exists. The OpenAPI override, the request-validation exception
# handler, and the guard-stream privacy gate stay defined in this module.
from .routers import register_all as _register_all_routers  # noqa: E402

_register_all_routers(app)


# ---------- M95 — integrations dispatcher (network-capable process) -------
#
# The WebUI is the network-capable, non-motor process, so it owns the
# integrations dispatcher: a daemon poller that tails the categorisation ring
# and fans each NEW event out to every enabled integration (Slack today). We
# start it on the ASGI `startup` event — NOT at import time — so merely
# importing `server` (as the whole test suite does) never spawns a background
# thread or touches the network. `spawn_default_dispatcher` is a no-op when no
# integration is registered, and the loop is best-effort (it can never crash
# the WebUI). Disable entirely with REACHY_INTEGRATIONS_DISABLED=1.

_integrations_dispatcher = None  # populated at startup; kept for introspection/stop
_integrations_detection_feed = None  # M96 — detection feed daemon, same lifecycle
_slack_monitor = None  # inbound Slack channel-monitor daemon, same lifecycle


def _warm_animation_audio_cache() -> None:
    """Background: build has_sound map so first /state chip is not a cold hit."""
    try:
        from ..expression.animation_audio import counts_summary
        c = counts_summary()
        log.info(
            "animation-audio: prewarmed counts total=%s with_sound=%s",
            c.get("total"), c.get("with_sound"),
        )
    except Exception:
        log.debug("animation-audio: prewarm failed (non-fatal)", exc_info=True)


@app.on_event("startup")
async def _install_token_log_redaction() -> None:
    # uvicorn (re)configures its loggers when it starts; attach the
    # token-scrubbing filter again once that has happened (issue #56, C4).
    _auth.install_log_redaction()


@app.get("/openapi.json", include_in_schema=False, dependencies=_FAMILY)
async def _openapi_json() -> JSONResponse:
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False, dependencies=_FAMILY)
async def _swagger_docs() -> HTMLResponse:
    from fastapi.openapi.docs import get_swagger_ui_html
    return get_swagger_ui_html(openapi_url="/openapi.json", title=app.title + " — docs")


@app.get("/redoc", include_in_schema=False, dependencies=_FAMILY)
async def _redoc_docs() -> HTMLResponse:
    from fastapi.openapi.docs import get_redoc_html
    return get_redoc_html(openapi_url="/openapi.json", title=app.title + " — redoc")


@app.on_event("startup")
async def _start_integrations_dispatcher() -> None:
    global _integrations_dispatcher
    # Prewarm animation-audio map off the event loop (disk scan ~seconds).
    try:
        import threading
        threading.Thread(
            target=_warm_animation_audio_cache,
            name="anim-audio-prewarm",
            daemon=True,
        ).start()
    except Exception:
        log.debug("animation-audio: could not start prewarm thread", exc_info=True)
    if os.environ.get("REACHY_INTEGRATIONS_DISABLED", "").strip().lower() in (
        "1", "true", "yes", "on",
    ):
        log.info("integrations dispatcher disabled via REACHY_INTEGRATIONS_DISABLED")
        return
    try:
        from ..integrations import registry as _ireg  # noqa: F401 (self-registers Slack + FTP)
        from ..integrations.dispatcher import spawn_default_dispatcher
        _integrations_dispatcher = spawn_default_dispatcher()
        # M96 — the detection feed (guard gallery → detection integrations, e.g.
        # FTP frame upload). Separate daemon from the categorisation dispatcher;
        # starts only if a detection-consuming integration is registered.
        from ..integrations.detection_feed import spawn_default_detection_feed
        global _integrations_detection_feed
        _integrations_detection_feed = spawn_default_detection_feed()
        # Inbound Slack channel monitor: poll watched channels for new messages
        # and enqueue notifications. Cheap no-op until channels are watched + a
        # read-scoped token is set; toggled live from the Integrations tab.
        from ..integrations.slack_monitor import spawn_default_monitor
        global _slack_monitor
        _slack_monitor = spawn_default_monitor()
    except Exception:
        log.exception("integrations dispatcher: startup hook raised (non-fatal)")


# ---------- M53 — re-export moved public response models -----------------
#
# The /primitives response models physically moved to webui.routers.primitives
# with their routes. Re-export them under their original names so any importer
# of `webui.server.PrimitiveCatalogResponse` (etc.) keeps resolving — the
# OpenAPI component-schema names are derived from the class names regardless of
# where the class is defined, so the schema surface is unchanged.
from .routers.primitives import (  # noqa: E402,F401
    PrimitiveCatalogEntry,
    PrimitiveCatalogCounts,
    PrimitiveCatalogResponse,
    PrimitiveByMoodEntry,
    PrimitiveByMoodResponse,
    _primary_mood_category,
)





# ============================================================
# Debug Endpoints (under /api/debug; auth-gated — not LAN-public)
# ============================================================
# Status is FAMILY; force-sleep / force-awake / trigger routes are ADMIN
# so LAN clients in enforce mode cannot sleep/wake/trigger without a token.
# Loopback + TestClient still bypass via auth.is_loopback.

from fastapi import APIRouter
import logging

log = logging.getLogger(__name__)

debug_router = APIRouter(prefix="/api/debug", tags=["debug"])

@debug_router.get("/status", dependencies=_FAMILY)
async def debug_status():
    try:
        from reachy_subconscious_expression_app.behaviours import active_mode, idle_mode
        from reachy_subconscious_expression_app.guard import boot as guard_boot
        return {
            "boot_mode": guard_boot.mode(),
            "active_mode": {
                "enabled": active_mode.config()[0],
                "min_level": active_mode.config()[1],
            },
            "idle_mode": {
                "enabled": idle_mode.config()[0],
                "sleep_after_s": idle_mode.config()[1],
                "animate_every_s": idle_mode.config()[2],
            }
        }
    except Exception as e:
        log.exception("[DEBUG] Failed to get status")
        return {"error": str(e)}

@debug_router.post("/active-mode/trigger-noise-breach", dependencies=_ADMIN)
async def debug_trigger_noise_breach():
    log.warning("[DEBUG][NOISE-BREACH] Endpoint called — simulating upward noise breach")
    try:
        from reachy_subconscious_expression_app.behaviours import active_mode
        cfg = active_mode.config()
        if not cfg[0]:
            return {"success": False, "message": "Active Mode is currently disabled."}
        return {
            "success": True,
            "message": "Noise breach simulation accepted.",
            "active_mode_config": {
                "enabled": cfg[0],
                "min_level": cfg[1],
                "presence_grace_s": cfg[2],
                "cooldown_s": cfg[3],
                "dance_on_person_detection": cfg[4] if len(cfg) > 4 else True,
            }
        }
    except Exception as e:
        log.exception("[DEBUG][NOISE-BREACH] Failed")
        return {"success": False, "error": str(e)}

@debug_router.post("/force-sleep", dependencies=_ADMIN)
async def debug_force_sleep():
    log.warning("[DEBUG] /force-sleep called")
    try:
        from reachy_subconscious_expression_app.guardian.orchestrator import request_sleep
        request_sleep()
        return {"success": True, "message": "Sleep requested via orchestrator"}
    except Exception as e:
        log.warning(f"[DEBUG] force-sleep failed: {e}")
        return {"success": False, "error": str(e)}

@debug_router.post("/force-awake", dependencies=_ADMIN)
async def debug_force_awake():
    log.warning("[DEBUG] /force-awake called")
    try:
        from reachy_subconscious_expression_app.guardian.orchestrator import request_awake
        request_awake()
        return {"success": True, "message": "Awake requested via orchestrator"}
    except Exception as e:
        log.warning(f"[DEBUG] force-awake failed: {e}")
        return {"success": False, "error": str(e)}

@debug_router.post("/trigger-animation", dependencies=_ADMIN)
async def debug_trigger_animation():
    log.warning("[DEBUG] /trigger-animation called")
    try:
        from reachy_subconscious_expression_app.behaviours import idle_mode
        idle_mode.trigger_animation()
        return {"success": True, "message": "Animation triggered"}
    except Exception as e:
        return {"success": False, "error": str(e)}

app.include_router(debug_router)


def _state_agents() -> dict:
    try:
        from reachy_subconscious_expression_app.agents.tracker import list_active_runs
        from reachy_subconscious_expression_app.agents import registry as ag_reg
        active = list_active_runs()
        selected = ag_reg.selected_agent()
        return {
            "running_count": len(active),
            "active_runs": active,
            "selected_agent": getattr(selected, "name", "none"),
            "running_names": list({r.get("agent", "hermes") for r in active}),
        }
    except Exception:
        return {"running_count": 0, "active_runs": [], "selected_agent": "none", "running_names": []}

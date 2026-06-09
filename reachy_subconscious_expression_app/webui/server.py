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

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Query, Request, WebSocket, WebSocketDisconnect, Form, Body
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from .. import live_contracts
from . import rate_limit as _rl
from . import state_source as src
from .auth import require_tier

# M49.6 — sensitivity-tier dependency lists used on each route decorator.
# Three tiers per critic 4's sensitivity matrix:
#   - PUBLIC: no token required (HTML root, /api, /state, /health,
#     /notify/vocabulary, /notify/queue_backend, /primitives*, /ws/state,
#     /docs, /redoc, /openapi.json, /static/*)
#   - FAMILY: token required, basic ops (HTML tabs, /notify POSTs, ack,
#     persona/voice select, sleep/wake, GET /notify/quiet, etc.)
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


app = FastAPI(
    title="Reachy Subconscious Expression",
    openapi_tags=tags_metadata,
)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# M51 — one-shot copy of /tmp/reachy-* legacy state into the new XDG
# state dir. Runs at module-import time so it completes BEFORE any route
# handler (or downstream import) touches a persistent state path. Belt-
# and-braces with subconscious/service.py so whichever process starts
# first heals the install; idempotent if both run. Logged at INFO inside
# the helper; failures swallowed (we never block startup).
try:
    from ..state_paths import auto_migrate_from_tmp as _m51_auto_migrate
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
    "/agents/select",
    "/agents/enabled",
    "/agents/submit",
    "/sleep",
    "/wake",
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

# Visual grouping for the top nav (12 flat tabs → 3 buckets) — purely
# presentational. `NAV` (flat) is kept as a derived list so any older
# callers / tests that still reference the flat shape continue to work.
NAV_GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Live", [
        ("overview", "Overview"),
        ("signals", "Signals"),
        ("guard", "Guard"),
        ("motors", "Motors"),
        ("diary", "Diary"),
        ("behaviours", "Behaviours"),
    ]),
    ("Configure", [
        ("backends", "Backends"),
        ("voice", "Voice"),
        ("personas", "Personas"),
        ("wake_words", "Wake words"),
        ("credentials", "Credentials"),
        ("prompts", "Prompts"),
    ]),
    ("Extend", [
        ("tools", "Tools"),
        ("skills", "Skills"),
        ("agents", "Agents"),
        ("mcp_bridges", "MCP Bridges"),
    ]),
]
NAV = [item for _, items in NAV_GROUPS for item in items]


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    ctx.setdefault("nav", NAV)
    ctx.setdefault("nav_groups", NAV_GROUPS)
    ctx.setdefault("page", template)
    return TEMPLATES.TemplateResponse(request, f"{template}.html", ctx)


# ---------- routes --------------------------------------------------------

@app.get("/", response_class=HTMLResponse, tags=["webui"])
async def root(request: Request) -> HTMLResponse:
    # PUBLIC — root redirect must always work (no token) so a browser
    # bookmark survives even when REACHY_TOKEN is unset.
    return RedirectResponse(url="/overview", status_code=307)


# Most routes were extracted into the `webui.routers` package in M53 (PURE
# re-org). They are attached to `app` via `routers.register_all(app)` at the
# bottom of this module, after every shared helper/constant they reference is
# defined. The `/` redirect above, the `/state` aggregator + its `_state_*`
# helpers (heavily monkeypatched by tests), `/transcript`,
# `/ambient_noise/history`, `/health`, the `/ws/state` websocket, the landing
# endpoint, the OpenAPI override, the request-validation exception handler,
# and the guard-stream privacy gate stay defined here.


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


@app.get("/health", tags=["state"])
async def health() -> dict:
    return {"ok": True, "ts": time.time()}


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
# this aggregator only reads them. Paths env-overridable so the producers
# can adopt the same default without code coupling.
_AMBIENT_NOISE_FILE_DEFAULT = "/tmp/reachy-ambient-noise.json"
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
    motors_at_rest: bool
    holding_for_silence: bool | None  # M47 future; null until wired


class _StateConscious(BaseModel):
    alive: bool
    last_heartbeat_ts: float | None
    session_id: str | None


class _StateGuardian(BaseModel):
    state: str  # SLEEPING / IDLE / LISTENING / unknown
    wake_word_armed: bool | None  # null when the guardian file is missing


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


# M59.2 — how many recent transcript rows /state inlines. The full feed
# (with since_s / limit query params) lives on GET /transcript.
_STATE_TRANSCRIPT_TAIL = 10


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
    state = ms.read_state(path) or ms._empty_state()
    return {
        "alive": alive,
        "tick_interval_s": float(SubconsciousService.POLL_INTERVAL_S),
        "queue_depth": int(state.get("queue_depth") or 0),
        "current_primitive": state.get("current_primitive"),
        "kind": state.get("kind"),
        "started_at": state.get("started_at"),
        "duration_s": state.get("duration_s"),
        "completed_count": int(state.get("completed_count") or 0),
        "motors_at_rest": bool(state.get("motors_at_rest", True)),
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
    if not isinstance(snap, dict):
        return {"state": "unknown", "wake_word_armed": None}
    state = snap.get("state")
    armed = snap.get("wake_word_armed")
    return {
        "state": str(state) if state else "unknown",
        "wake_word_armed": bool(armed) if armed is not None else None,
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
        from reachy_subconscious_expression_app.primitive_tags import (
            categories_for_mood, pool_for_mood,
        )
        # categories_for_mood returns a list of category-name strings
        # (the `Category` literal type), so no `.name` projection here.
        return {
            "top_categories": list(categories_for_mood(axes, top_n=3)),
            "candidate_primitives": list(pool_for_mood(axes, top_n=3)[:12]),
        }
    except Exception:
        return {"top_categories": [], "candidate_primitives": []}


def _state_mood() -> dict:
    """Live mood snapshot. If the singleton isn't initialised in this
    process (common for the sidecar WebUI), fall back to the documented
    baseline rather than constructing one — instantiating MoodState reads
    disk and would change observable behavior on every /state call.

    M27.1 — also carries `top_categories` + `candidate_primitives` (same
    derivation the WS push uses) so the Signals mood card can paint the
    full card from this block on first load."""
    from reachy_subconscious_expression_app import mood_state as ms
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
    q = default_queue()
    backend = "jsonl" if isinstance(q, NotificationQueue) else "mqtt"
    stats = q.stats()
    pending = int(stats.get("pending") or 0)
    delivered = stats.get("delivered")
    delivered_count = int(delivered) if isinstance(delivered, int) else None
    urgent_pending = 0
    try:
        for item in q.peek_undelivered():
            urg = (item.request or {}).get("urgency") or "medium"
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
    from reachy_subconscious_expression_app.personas import current_persona
    p = current_persona()
    return {"id": p.id, "name": p.name}


def _state_voice_engine() -> str | None:
    """Just the engine id (e.g. "piper"). The full selection lives on /voice."""
    from reachy_subconscious_expression_app.tts import engines as tts
    sel = tts.current_selection()
    if isinstance(sel, dict):
        return sel.get("engine_id") or sel.get("engine") or sel.get("id")
    return None


def _state_model_id() -> str | None:
    from reachy_subconscious_expression_app import llm_models
    return llm_models.read_current_model()


def _ambient_noise_file() -> Path:
    """Env-overridable for tests and for keeping the M50.1 producer + this
    reader in lockstep. Default mirrors the spec'd /tmp path."""
    return Path(os.environ.get(
        "REACHY_AMBIENT_NOISE_FILE", _AMBIENT_NOISE_FILE_DEFAULT,
    ))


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


@app.get("/state", response_model=StateResponse, tags=["state"])
async def state_aggregator() -> StateResponse:
    """M49.4 — one-call snapshot of the live system state.

    Replaces a UI's previous fan-out (currently 5+ separate GETs +
    /tmp scrapes) with one stable JSON shape. Sub-block failure is
    isolated: a broken helper turns into a `null` field, never a 500.

    See `StateResponse` for the full schema (visible in /docs).
    """
    from datetime import datetime, timezone
    return StateResponse(
        ts=datetime.now(tz=timezone.utc).isoformat(),
        subconscious=_safe(_state_subconscious),
        conscious=_safe(_state_conscious),
        guardian=_safe(_state_guardian),
        mood=_safe(_state_mood),
        queue=_safe(_state_queue),
        quiet_mode=_safe(_state_quiet),
        intro_pool_mode=_safe(_state_intro_pool_mode),
        current_persona=_safe(_state_persona),
        current_voice_engine=_safe(_state_voice_engine),
        current_model_id=_safe(_state_model_id),
        # M50.3 — sensor + history sub-blocks. Both isolated; missing
        # files yield null / [] rather than 500.
        ambient_noise=_safe(_state_ambient_noise),
        auto_quiet_history=_safe(_state_auto_quiet_history, default=[]) or [],
        # M59 — conversation-pipeline sub-blocks (guardian state above is
        # already real via _state_guardian). Both isolated: missing files
        # yield null / [] rather than 500.
        conv_backend=_safe(_state_conv_backend),
        transcript=_safe(_state_transcript, default=[]) or [],
    )


# ---------- M59.2 — transcript + categorisation feed ---------------------
#
# The full heard-text + LLM-categorisation feed. /state inlines only a
# compact tail (_STATE_TRANSCRIPT_TAIL); this endpoint exposes the whole
# ring with since_s / limit filtering so the Signals tab can poll it
# independently. `model_id` is the currently-selected expression LLM so
# the UI can show which model produced the categorisations.

class TranscriptResponse(BaseModel):
    """Shape of GET /transcript."""
    model_id: str | None
    count: int
    events: list[_StateTranscriptEvent]


@app.get("/transcript", response_model=TranscriptResponse, tags=["state"])
async def transcript_feed(
    since_s: float | None = Query(
        None, description="Keep only events within the last N seconds."
    ),
    limit: int | None = Query(
        None, ge=0, description="Keep only the most recent N events."
    ),
) -> TranscriptResponse:
    """M59.2 — heard-utterance + LLM-categorisation feed (oldest→newest).

    Each row pairs the heard text with the expression LLM's categorisation
    (intent / primitives / intensity). `model_id` names the model that
    produced those categorisations. Missing transcript file → empty list
    (never 500)."""
    events = _safe(
        lambda: live_contracts.read_transcript_events(since_s=since_s, limit=limit),
        default=[],
    ) or []
    rows = [_normalise_transcript_event(e) for e in events]
    return TranscriptResponse(
        model_id=_safe(_state_model_id),
        count=len(rows),
        events=rows,
    )


# ---------- M50.5 — ambient-noise history (time series) ------------------
#
# The M50.1 publisher only writes a point-in-time snapshot; M50.5 adds a
# bounded in-memory deque (HISTORY_MAXLEN entries ≈ 5 h at 5 s cadence)
# that the publisher rewrites WHOLE to a tmpfs JSON file every tick. This
# endpoint reads that snapshot + filters by ``since_s`` so the Signals
# tab can render a real time-series chart.
#
# History was originally a SD-card-resident append-JSONL; rewritten
# 2026-05-17 per user correction "the serverside should just be in
# memory i dont need it wearing out the disk for this". The tmpfs
# snapshot at /tmp/reachy-ambient-noise-history.json is RAM-backed
# (zero SD wear) and survives only as long as the publisher process —
# accepted tradeoff. The endpoint contract (`{ts_now, since_s, count,
# thresholds, samples[]}`) is unchanged.

_AMBIENT_HISTORY_DEFAULT_SINCE_S = 3600   # 1 h
_AMBIENT_HISTORY_MAX_SINCE_S = 18000      # 5 h — matches the publisher cap


class _AmbientHistorySample(BaseModel):
    """One entry from the in-memory deque — mirrors the publisher's
    per-entry shape.

    `rms` is nullable because the publisher writes `null` when the conv
    app owns the mic (`suppressed=true`). Keeping the entry in the response
    lets the UI render the suppression gap instead of inferring silence.
    """
    ts: float
    rms: float | None
    classification: str
    suppressed: bool


class _AmbientHistoryResponse(BaseModel):
    """M50.5 — tail of the ambient-noise time series.

    `thresholds` is re-attached at the top level (rather than per-sample)
    so the chart can draw threshold bands without per-entry repetition.
    Read from the live snapshot file (so retuning shows up immediately);
    falls back to the publisher's defaults if the snapshot is missing.
    """
    ts_now: float
    since_s: int
    count: int
    thresholds: dict[str, float]
    samples: list[_AmbientHistorySample]


def _ambient_noise_history_file() -> Path:
    """Resolve the M50.5 in-memory history snapshot file. Delegates to
    ``wakewords.ambient_noise.ambient_noise_history_file()`` so the
    producer and this reader cannot drift apart. Env-overridable via
    REACHY_AMBIENT_NOISE_HISTORY_FILE; default
    ``/tmp/reachy-ambient-noise-history.json`` (tmpfs/RAM)."""
    from reachy_subconscious_expression_app.wakewords.ambient_noise import (
        ambient_noise_history_file,
    )
    return ambient_noise_history_file()


def _ambient_history_thresholds() -> dict[str, float]:
    """Read the live thresholds from the snapshot file so the chart
    bands match what the publisher is currently using. Falls back to the
    publisher defaults if the snapshot is unreadable."""
    from reachy_subconscious_expression_app.wakewords.ambient_noise import (
        DEFAULT_THRESHOLDS,
    )
    snap = _safe(_state_ambient_noise)
    if isinstance(snap, dict):
        th = snap.get("thresholds")
        if isinstance(th, dict) and th:
            try:
                return {k: float(v) for k, v in th.items()}
            except (TypeError, ValueError):
                pass
    return dict(DEFAULT_THRESHOLDS)


def _read_ambient_history(path: Path, since_ts: float) -> list[dict]:
    """Filter the tmpfs snapshot (JSON array of entries) to those with
    ``ts >= since_ts``.

    Missing file → empty list (no 500). Malformed JSON → empty list
    (same failure-isolation pattern as `_state_auto_quiet_history`).

    The whole file is one ``json.load`` because the publisher writes
    the whole deque atomically (tmp+rename), so a partial read is
    impossible — no need for the per-line skip logic the JSONL version
    used to carry.
    """
    if not path.exists():
        return []
    try:
        raw = path.read_text()
    except OSError:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []
    out: list[dict] = []
    for row in entries:
        if not isinstance(row, dict):
            continue
        ts = row.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        if ts < since_ts:
            continue
        rms = row.get("rms")
        out.append({
            "ts": float(ts),
            "rms": (float(rms) if isinstance(rms, (int, float)) else None),
            "classification": str(row.get("classification") or "silent"),
            "suppressed": bool(row.get("suppressed", False)),
        })
    return out


@app.get(
    "/ambient_noise/history",
    response_model=_AmbientHistoryResponse,
    tags=["state"],
    responses={400: _ERR_400},
)
async def ambient_noise_history(
    since_s: int = Query(
        _AMBIENT_HISTORY_DEFAULT_SINCE_S,
        ge=1, le=_AMBIENT_HISTORY_MAX_SINCE_S,
        description=(
            "How far back to return samples, in seconds. Default 3600 (1 h),"
            f" capped at {_AMBIENT_HISTORY_MAX_SINCE_S} (5 h — matches the"
            " publisher's in-memory deque cap)."
        ),
    ),
) -> _AmbientHistoryResponse:
    """M50.5 — tail of the ambient-noise time series read from the
    tmpfs snapshot the M50.1 publisher rewrites on every ~5 s tick.

    Failure-isolated: missing file → ``{count: 0, samples: []}`` rather
    than 500. Returned `thresholds` come from the live snapshot so the
    chart's band lines match the publisher's current cutpoints.

    The Signals tab's chart calls this once per refresh and replays the
    full window each time — keeps the client stateless and lets the user
    flip between window pills (5 min / 30 min / 1 h / 6 h / 5 h-max)
    without page reloads. History does NOT survive publisher-process
    restart (in-memory deque + tmpfs snapshot, both wiped on
    restart/reboot) — accepted tradeoff per user correction 2026-05-17.
    """
    now = time.time()
    path = _ambient_noise_history_file()
    since_ts = now - float(since_s)
    samples_raw = _safe(
        lambda: _read_ambient_history(path, since_ts),
        default=[],
    ) or []
    samples = [_AmbientHistorySample(**s) for s in samples_raw]
    return _AmbientHistoryResponse(
        ts_now=now,
        since_s=since_s,
        count=len(samples),
        thresholds=_ambient_history_thresholds(),
        samples=samples,
    )


# ---------- ambient-noise classification thresholds (editable) -----------
#
# The five noise CLASSES (silent..very_loud) are defined by four ascending
# cutpoints. They drive the live badge, the chart's band lines AND the antenna
# height (a grouped noise meter). The dashboard lets the operator retune them;
# the value is persisted (survives reboot) and the publisher re-reads it live.


class _ThresholdsBody(BaseModel):
    """The four ascending cutpoints, each a normalised RMS in [0, 1]."""

    silent: float
    quiet: float
    normal: float
    loud: float


def _ambient_bands_view() -> list[dict]:
    """The 5 classes with their ``[lo, hi)`` RMS range + the antenna height
    each maps to — everything the UI needs to render the editor + ranges."""
    from reachy_subconscious_expression_app.wakewords.ambient_noise import thresholds
    from reachy_subconscious_expression_app import antenna

    th = thresholds()
    fr = antenna.band_fractions()
    edges = [0.0, th["silent"], th["quiet"], th["normal"], th["loud"], 1.0]
    names = ["silent", "quiet", "normal", "loud", "very_loud"]
    return [
        {
            "name": names[i],
            "lo": round(edges[i], 4),
            "hi": round(edges[i + 1], 4),
            "antenna_pct": round(fr.get(names[i], 0.5) * 100),
        }
        for i in range(5)
    ]


@app.get("/ambient_noise/thresholds", tags=["state"])
async def get_ambient_thresholds() -> dict:
    """Current classification cutpoints + the 5 bands (range + antenna height).

    Read by the Signals tab's classification editor so it can show each class's
    numeric range and the antenna % it maps to."""
    from reachy_subconscious_expression_app.wakewords.ambient_noise import thresholds

    return {"thresholds": thresholds(), "bands": _ambient_bands_view()}


@app.post(
    "/ambient_noise/thresholds",
    tags=["state"],
    dependencies=_FAMILY,
    responses={400: _ERR_400},
)
async def set_ambient_thresholds(body: _ThresholdsBody) -> JSONResponse:
    """Persist operator-edited cutpoints (FAMILY tier). 400 unless four
    strictly-ascending values in [0, 1]. The guardian's publisher re-reads them
    on its next tick, so a change takes effect live."""
    from reachy_subconscious_expression_app.wakewords.ambient_noise import (
        set_thresholds,
    )

    if not set_thresholds(body.model_dump()):
        return JSONResponse(
            {"ok": False,
             "error": "thresholds must be four strictly-ascending values in [0, 1]"},
            status_code=400,
        )
    return JSONResponse(
        {"ok": True, "thresholds": body.model_dump(), "bands": _ambient_bands_view()}
    )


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


# ---------- antenna-listening toggle -------------------------------------
#
# The antennas-follow-the-room's-noise animation is OFF by default; this
# toggles it. Persistent + read live by the subconscious motor loop.


class _AntennaBody(BaseModel):
    """Antenna-listening on/off."""

    enabled: bool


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
    snap = live_contracts.read_guardian_state()
    return bool(isinstance(snap, dict) and snap.get("guard_mode_engaged") is True)


def _guard_frame_generator():
    """Yield MJPEG multipart parts from the latest published camera frame.

    Re-reads ``guard_mode_engaged`` every iteration and BREAKS (ends the
    stream) the instant it goes false, so disengaging guard mode kills any
    in-flight stream. Frames come from ``live_contracts.read_camera_frame``;
    ``None`` (no frame yet) is skipped rather than emitted. Polls at
    ``_GUARD_STREAM_POLL_S`` (~12 Hz) and only emits a part when the frame
    bytes change, so a static frame isn't re-pushed every tick."""
    boundary = f"--{_GUARD_STREAM_BOUNDARY}".encode("ascii")
    last: bytes | None = None
    while True:
        # Privacy gate, re-checked every loop: the moment guard mode is
        # disengaged we stop the stream cold.
        if not _guard_mode_engaged():
            break
        frame = live_contracts.read_camera_frame()
        if frame and frame != last:
            last = frame
            yield (
                boundary + b"\r\n"
                + b"Content-Type: image/jpeg\r\n"
                + b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                + frame + b"\r\n"
            )
        time.sleep(_GUARD_STREAM_POLL_S)


# ---------- websocket: live state feed ------------------------------------

@app.websocket("/ws/state")
async def ws_state(ws: WebSocket) -> None:
    """Push state snapshots at 1 Hz. M2 sends the announce-marker; later
    milestones will broadcast the real desires queue + state-machine
    transitions through this same channel.

    Also pushes a small ``header`` block (persona / voice engine /
    quiet-mode) so the global header chips can stay live without a
    second polling loop. Each sub-block is isolated via `_safe()`."""
    await ws.accept()
    log.info("ws client connected")
    try:
        while True:
            await ws.send_json({
                "ts": time.time(),
                "signals": src.signals_snapshot(),
                "current_milestone": _milestone_payload(src.current_milestone()),
                "header": {
                    "persona": _safe(_state_persona),
                    "voice_engine": _safe(_state_voice_engine),
                    "quiet_mode": _safe(_state_quiet),
                },
                # M75 — global top-bar noise ticker reads this off the same
                # 1 Hz socket (no second polling loop). `_safe` so a missing
                # ambient file never breaks the feed.
                "ambient_noise": _safe(_state_ambient_noise),
            })
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        log.info("ws client disconnected")


def _milestone_payload(m: src.Milestone | None) -> dict | None:
    if m is None:
        return None
    return {"id": m.id, "status": m.status, "title": m.title, "one_line": m.one_line}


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
# All route groups except the ones above (the `/` redirect, the /state
# aggregator + its monkeypatched `_state_*` helpers, /transcript,
# /ambient_noise/history, /health, the landing endpoint, /ws/state, the
# OpenAPI override, the request-validation exception handler, and the
# guard-stream privacy gate) were extracted into webui.routers.* (PURE
# re-org, ZERO behaviour change). They are attached here, at the very bottom
# of the module, so each router's register() resolves the fully-initialised
# `server` module and every shared helper/constant it captures
# (`_render`, `_FAMILY`/`_ADMIN`, the four `_*_payload` builders,
# `_guard_mode_engaged`, `_GUARD_STREAM_BOUNDARY`, …) already exists.
from .routers import register_all as _register_all_routers  # noqa: E402

_register_all_routers(app)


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


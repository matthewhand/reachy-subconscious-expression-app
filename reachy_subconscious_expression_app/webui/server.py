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


@app.get("/overview", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def overview(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app.personas import (
        list_personas, default_persona, current_persona,
    )
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        resolve_wake_models,
    )
    armed = set(resolve_wake_models())
    return _render(
        request, "overview",
        personas=list_personas(),
        default_id=default_persona().id,
        current_id=current_persona().id,
        armed=armed,
    )


@app.get("/wake_words", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def wake_words(request: Request) -> HTMLResponse:
    return _render(request, "wake_words", words=src.wake_words())


@app.get("/backends", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def backends(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app import llm_models
    return _render(
        request, "backends",
        backends=src.backends(),
        curated_models=llm_models.list_curated_with_measurements(),
        current_model=llm_models.read_current_model(),
    )


@app.post("/backends/model", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def backends_set_model(model_id: str = Form(...)) -> JSONResponse:
    """M31 — persist the active LLM model id (curated or freeform)."""
    from reachy_subconscious_expression_app import llm_models
    model_id = model_id.strip()
    if not model_id:
        return JSONResponse({"ok": False, "error": "model_id is required"}, status_code=400)
    llm_models.write_current_model(model_id)
    return JSONResponse({"ok": True, "model_id": model_id, "curated": llm_models.is_curated(model_id)})


@app.post("/backends/model/test", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400,
                     502: {"model": ErrorResponse, "description": "Upstream LLM call failed."},
                     504: {"model": ErrorResponse, "description": "Upstream LLM probe timed out."}})
async def backends_test_model(
    model_id: str = Form(...),
    with_tool: str = Form("true"),
) -> JSONResponse:
    """M31 — live probe a model: roundtrip + (optional) tool-call check.

    Reads the HF token from `~/.cache/huggingface/token` (file produced by
    `huggingface-cli login`). 30 s timeout.
    """
    import asyncio as _aio
    import time as _time
    from openai import AsyncOpenAI
    from reachy_subconscious_expression_app import llm_models

    token = llm_models.hf_token()
    if not token:
        return JSONResponse(
            {"ok": False,
             "error": "no HF token in env or ~/.cache/huggingface/token",
             "hint": "Run `huggingface-cli login` or set HF_TOKEN env var."},
            status_code=400,
        )
    want_tool = with_tool.lower() in ("1", "true", "yes", "on")

    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get current weather for a city. Returns Celsius.",
            "parameters": {"type": "object",
                           "properties": {"city": {"type": "string"}},
                           "required": ["city"]},
        }
    }] if want_tool else None

    client = AsyncOpenAI(
        api_key=token,
        base_url=llm_models.hf_router_base_url(),
        timeout=30,
    )

    async def _probe():
        t0 = _time.time()
        msgs = (
            [{"role": "user", "content": "What's the weather in Paris? Use the tool."}]
            if want_tool else
            [{"role": "user", "content": "Say the literal word OK and nothing else."}]
        )
        kwargs = dict(model=model_id, messages=msgs, max_tokens=200)
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        r = await client.chat.completions.create(**kwargs)
        dt_ms = int((_time.time() - t0) * 1000)
        msg = r.choices[0].message
        tcs = msg.tool_calls or []
        return {
            "ok": True,
            "model_id": model_id,
            "latency_ms": dt_ms,
            "tool_called": bool(tcs),
            "tool_name": tcs[0].function.name if tcs else None,
            "tool_args": tcs[0].function.arguments if tcs else None,
            "reply_text": msg.content,
            "wanted_tool": want_tool,
        }

    try:
        result = await _aio.wait_for(_probe(), timeout=35.0)
    except _aio.TimeoutError:
        return JSONResponse({"ok": False, "error": "probe timed out after 35s"}, status_code=504)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=502)
    # Record the measured latency so the UI tier display can self-update.
    from reachy_subconscious_expression_app import llm_models as _lm
    if _lm.is_curated(model_id):
        result["measured_tier"] = _lm.write_measured_latency(model_id, result["latency_ms"])
    return JSONResponse(result)


@app.post("/backends/model/probe_all", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def backends_probe_all() -> JSONResponse:
    """M31 v2 — probe every curated model in parallel; persist latencies.

    Returns {results: [{model_id, latency_ms, tier, ok, tool_called, error}]}.
    Up to 60 s total (concurrent probes; each individually capped at 35 s).
    """
    import asyncio as _aio
    import time as _time
    from openai import AsyncOpenAI
    from reachy_subconscious_expression_app import llm_models as _lm

    token = _lm.hf_token()
    if not token:
        return JSONResponse(
            {"ok": False,
             "error": "no HF token in env or ~/.cache/huggingface/token",
             "hint": "Run `huggingface-cli login` or set HF_TOKEN env var."},
            status_code=400,
        )
    client = AsyncOpenAI(api_key=token, base_url=_lm.hf_router_base_url(), timeout=35)
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get current weather for a city.",
            "parameters": {"type": "object",
                           "properties": {"city": {"type": "string"}},
                           "required": ["city"]},
        }
    }]

    async def _one(model_id: str) -> dict:
        t0 = _time.time()
        try:
            r = await _aio.wait_for(
                client.chat.completions.create(
                    model=model_id,
                    messages=[{"role": "user",
                               "content": "What's the weather in Paris? Use the tool."}],
                    tools=tools, tool_choice="auto", max_tokens=200,
                ),
                timeout=35.0,
            )
            dt = int((_time.time() - t0) * 1000)
            tcs = r.choices[0].message.tool_calls or []
            tier = _lm.write_measured_latency(model_id, dt)
            return {"model_id": model_id, "ok": True, "latency_ms": dt,
                    "tier": tier, "tool_called": bool(tcs)}
        except Exception as e:
            return {"model_id": model_id, "ok": False,
                    "error": f"{type(e).__name__}: {str(e)[:120]}"}

    coros = [_one(m.id) for m in _lm.CURATED_MODELS]
    results = await _aio.gather(*coros, return_exceptions=False)
    return JSONResponse({"ok": True, "results": results})


@app.get("/tools", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def tools(request: Request) -> HTMLResponse:
    return _render(request, "tools", tools=src.tools_by_thread())


@app.get("/prompts", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def prompts(request: Request) -> HTMLResponse:
    return _render(request, "prompts", prompts=src.prompts())


# /prompts/save is FAMILY per critic 4's sensitivity matrix (operator
# prompt edits are not a critical action; prompt text is consumed by the
# LLM, not executable config). Tagged `admin` in OpenAPI for grouping but
# the actual sensitivity is family.
@app.post("/prompts/save", tags=["admin"], dependencies=_FAMILY,
          responses={404: _ERR_404,
                     500: {"model": ErrorResponse, "description": "Disk write failure."}})
async def save_prompt(name: str = Form(...), text: str = Form(...)) -> JSONResponse:
    """Persist a prompt edit. `name` is one of the Prompt.name values."""
    for p in src.prompts():
        if p.name == name:
            try:
                p.path.parent.mkdir(parents=True, exist_ok=True)
                p.path.write_text(text)
                log.info("prompt %r saved (%d bytes)", name, len(text))
                return JSONResponse({"ok": True, "bytes": len(text)})
            except Exception as e:
                log.exception("prompt save failed")
                return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse({"ok": False, "error": f"unknown prompt {name!r}"}, status_code=404)


@app.get("/voice", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def voice(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app.tts import engines as tts
    return _render(request, "voice", sel=tts.current_selection())


@app.post("/voice/select", tags=["expression"], dependencies=_FAMILY,
          responses={500: {"model": ErrorResponse, "description": "Engine selection failed."}})
async def voice_select(engine: str = Form(...)) -> JSONResponse:
    try:
        from reachy_subconscious_expression_app.tts import engines as tts
        tts.set_selection(engine)
        log.info("voice engine set to %r", engine)
        return JSONResponse({"ok": True, "engine": engine})
    except Exception as e:
        log.exception("voice/select failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/voice/preview", tags=["expression"], dependencies=_FAMILY,
          responses={500: {"model": ErrorResponse, "description": "TTS preview failed."}})
async def voice_preview(text: str = Form(...), engine: str = Form("")) -> JSONResponse:
    try:
        from reachy_subconscious_expression_app.tts import speak
        from reachy_subconscious_expression_app.tts import engines as tts
        chosen_engine = engine or None
        ok = speak(text, engine=chosen_engine)
        resolved_id, _ = tts.get_engine(chosen_engine)
        return JSONResponse({"ok": ok, "engine_id": resolved_id})
    except Exception as e:
        log.exception("voice/preview failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/personas", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def personas(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app.personas import list_personas, default_persona
    return _render(
        request, "personas",
        personas=list_personas(),
        default_id=default_persona().id,
        tools_per_persona=src.tools_by_thread(),
    )


@app.get("/personas/current", tags=["expression"], dependencies=_FAMILY)
async def personas_current() -> JSONResponse:
    """Read the currently-selected persona (file-backed, persists across restarts).

    Returns the full persona record so callers don't need a second lookup."""
    from reachy_subconscious_expression_app.personas import current_persona, CURRENT_PERSONA_FILE
    p = current_persona()
    return JSONResponse({
        "id": p.id, "name": p.name, "voice": p.voice,
        "attitude": p.attitude, "wake_emotion": p.wake_emotion,
        "description": p.description,
        "source_file": str(CURRENT_PERSONA_FILE),
        "is_default": not CURRENT_PERSONA_FILE.exists(),
    })


@app.post("/personas/select", tags=["expression"], dependencies=_FAMILY,
          responses={400: _ERR_400})
async def personas_select(name: str = Form(...)) -> JSONResponse:
    """Set the live persona by display name or wake-id. Persists to disk so
    the next conv session + the subconscious thread pick it up on restart.
    Returns 400 on unknown name."""
    from reachy_subconscious_expression_app.personas import set_current_persona
    try:
        p = set_current_persona(name)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "id": p.id, "name": p.name})


@app.delete("/personas/current", tags=["expression"], dependencies=_FAMILY)
async def personas_clear() -> JSONResponse:
    """Forget the persisted pick. Next /personas/current returns the default."""
    from reachy_subconscious_expression_app.personas import clear_current_persona
    return JSONResponse({"ok": True, "cleared": clear_current_persona()})


# Render the bridges tab as admin — viewing it is the first step in
# registering a command=/bin/sh shell-exec bridge (the unauth-RCE vector
# critic 4 flagged). Whole /mcp_bridges family is admin.
@app.get("/mcp_bridges", response_class=HTMLResponse, tags=["webui"],
         dependencies=_ADMIN)
async def mcp_bridges(request: Request) -> HTMLResponse:
    import json as _json
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    base = reg.read_base_config()
    aggregate = reg.aggregate_with_base()
    return _render(
        request, "mcp_bridges",
        servers=reg.list_all(),
        aggregated_prompt=reg.aggregated_prompt_addendum(),
        base_json=_json.dumps(base, indent=2) if base else "",
        aggregate_json=_json.dumps(aggregate, indent=2),
        aggregate_count=len(aggregate.get("mcpServers", {})),
    )


@app.post("/mcp_bridges/toggle", tags=["admin"], dependencies=_ADMIN)
async def mcp_bridges_toggle(server_id: str = Form(...),
                             enabled: str = Form(...)) -> JSONResponse:
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    want = enabled.lower() in ("1", "true", "on", "yes")
    ok = reg.enable(server_id) if want else reg.disable(server_id)
    return JSONResponse({"ok": ok, "server_id": server_id, "enabled": want})


@app.post("/mcp_bridges/prompt_fragment", tags=["admin"], dependencies=_ADMIN)
async def mcp_bridges_prompt_fragment(server_id: str = Form(...),
                                       text: str = Form("")) -> JSONResponse:
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    ok = reg.set_prompt_fragment(server_id, text)
    return JSONResponse({"ok": ok, "server_id": server_id, "bytes": len(text)})


@app.post("/mcp_bridges/tool_filter", tags=["admin"], dependencies=_ADMIN)
async def mcp_bridges_tool_filter(
    server_id: str = Form(...),
    mode: str = Form("none"),
    tools: str = Form(""),
) -> JSONResponse:
    """M29.3 — set per-tool whitelist/blacklist. `tools` is comma-separated."""
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    names = [t.strip() for t in tools.split(",") if t.strip()]
    reg = MCPRegistry()
    ok = reg.set_tool_filter(server_id, mode, names)
    return JSONResponse({"ok": ok, "server_id": server_id, "mode": mode, "count": len(names)})


@app.post("/mcp_bridges/add_custom", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def mcp_bridges_add_custom(
    server_id: str = Form(...),
    display_name: str = Form(""),
    description: str = Form(""),
    command: str = Form("uvx"),
    args: str = Form(""),
    env_json: str = Form("{}"),
    prompt_fragment: str = Form(""),
) -> JSONResponse:
    """M29.4 — register a user-supplied MCP server. `args` is comma-separated;
    `env_json` is a JSON object of `{"KEY": "value" or "${VAR}"}` pairs."""
    import json as _json
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry, MCPServerConfig
    try:
        env_dict = _json.loads(env_json) if env_json.strip() else {}
        if not isinstance(env_dict, dict):
            raise ValueError("env_json must decode to an object")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"env_json invalid: {e}"}, status_code=400)
    cfg = MCPServerConfig(
        id=server_id,
        display_name=display_name or server_id,
        description=description,
        command=command,
        args=[a.strip() for a in args.split(",") if a.strip()],
        env={str(k): str(v) for k, v in env_dict.items()},
        source="custom",
        prompt_fragment=prompt_fragment,
        default_prompt_fragment=description,
    )
    reg = MCPRegistry()
    try:
        ok = reg.add_custom(cfg)
    except ValueError as e:
        # M49.7 — command allowlist rejection.
        return JSONResponse(
            {"ok": False, "error": str(e),
             "hint": "Set REACHY_MCP_COMMAND_ALLOWLIST to extend"},
            status_code=400,
        )
    return JSONResponse({"ok": ok, "server_id": server_id})


@app.post("/mcp_bridges/remove", tags=["admin"], dependencies=_ADMIN)
async def mcp_bridges_remove(server_id: str = Form(...)) -> JSONResponse:
    """M29.4 — remove a custom server (preloaded servers cannot be removed)."""
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    ok = reg.remove(server_id)
    return JSONResponse({"ok": ok, "server_id": server_id})


@app.get("/mcp_bridges/base", tags=["admin"], dependencies=_ADMIN)
async def mcp_bridges_get_base() -> JSONResponse:
    """M29.6 — return the user's base mcpServers JSON + the live aggregate."""
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    return JSONResponse({
        "base": reg.read_base_config(),
        "aggregate": reg.aggregate_with_base(),
    })


@app.post("/mcp_bridges/base", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def mcp_bridges_set_base(payload: str = Form(...)) -> JSONResponse:
    """M29.6 — accept a Claude-Desktop-shaped mcpServers JSON (or a bare
    `{id: {...}}` dict) as the launch base."""
    import json as _json
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    try:
        data = _json.loads(payload)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"invalid JSON: {e}"}, status_code=400)
    reg = MCPRegistry()
    try:
        wrote = reg.write_base_config(data)
    except ValueError as e:
        # M49.7 — command allowlist rejection (all-or-nothing).
        return JSONResponse(
            {"ok": False, "error": str(e),
             "hint": "Set REACHY_MCP_COMMAND_ALLOWLIST to extend"},
            status_code=400,
        )
    if not wrote:
        return JSONResponse(
            {"ok": False, "error": "shape must be {mcpServers: {id: {command, ...}}} or {id: {...}}"},
            status_code=400,
        )
    return JSONResponse({
        "ok": True,
        "aggregate_count": len(reg.aggregate_with_base().get("mcpServers", {})),
    })


@app.post("/mcp_bridges/base/clear", tags=["admin"], dependencies=_ADMIN)
async def mcp_bridges_clear_base() -> JSONResponse:
    """M29.6 — remove the user-supplied base config."""
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    cleared = MCPRegistry().clear_base_config()
    return JSONResponse({"ok": True, "cleared": cleared})


@app.post("/mcp_bridges/test", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400, 404: _ERR_404,
                     502: {"model": ErrorResponse, "description": "Bridge launch failed."},
                     504: {"model": ErrorResponse, "description": "Bridge probe timed out."}})
async def mcp_bridges_test(server_id: str = Form(...)) -> JSONResponse:
    """M29.4 — bring a bridge up briefly, list its tools, tear it down.

    Returns {ok, tool_count, tool_names, error} so the UI can render
    a per-server "Test" verdict. Times out at 30 s.
    """
    import asyncio as _aio
    from contextlib import AsyncExitStack
    from reachy_subconscious_expression_app.llm_harness import (
        resolve_bridge_launch, _apply_tool_filter,
    )
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry

    reg = MCPRegistry()
    server = reg.get(server_id)
    if server is None:
        return JSONResponse({"ok": False, "error": f"unknown server {server_id!r}"}, status_code=404)
    try:
        cfg = resolve_bridge_launch(server_id, registry=reg)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"resolve failed: {e}"}, status_code=400)

    async def _probe():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import os as _os
        async with AsyncExitStack() as stack:
            params = StdioServerParameters(
                command=cfg.command, args=cfg.args,
                env={**_os.environ, **cfg.env},
            )
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listing = await session.list_tools()
            filtered = _apply_tool_filter(listing.tools, server)
            return {
                "ok": True,
                "tool_count_discovered": len(listing.tools),
                "tool_count_after_filter": len(filtered),
                "tool_names": [t.name for t in filtered],
            }

    try:
        result = await _aio.wait_for(_probe(), timeout=30.0)
    except _aio.TimeoutError:
        return JSONResponse({"ok": False, "error": "bridge probe timed out after 30s"}, status_code=504)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"bridge launch failed: {e}"}, status_code=502)
    return JSONResponse(result)


@app.get("/signals", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def signals(request: Request) -> HTMLResponse:
    # M71 — the armed wake models feed the "simulate wake" picker so an
    # operator can fire any armed wake-word without being in the room.
    try:
        from reachy_subconscious_expression_app.guardian.orchestrator import (
            resolve_wake_models,
        )
        wake_models = list(resolve_wake_models())
    except Exception:
        log.debug("resolve_wake_models failed for signals page", exc_info=True)
        wake_models = []
    return _render(request, "signals", snap=src.signals_snapshot(),
                   wake_models=wake_models)


# M49.1 — top-level imports so FastAPI can resolve the type hints on the
# /notify-family route signatures + emit components/schemas entries at
# /openapi.json. Late in the module so we don't risk circulars.
from reachy_subconscious_expression_app.notifications import (  # noqa: E402
    NotificationRequest as _NotificationRequest,
    QuietRequest as _QuietRequest,
    BatchSummaryLLMRequest as _BatchSummaryLLMRequest,
    InterpretModeRequest as _InterpretModeRequest,
    IntroPoolModeRequest as _IntroPoolModeRequest,
    NotificationClassification as _NotificationClassification,
    SnoozeRequest as _SnoozeRequest,
)


@app.post("/notify", tags=["notifications"], dependencies=_FAMILY,
          responses={400: _ERR_400})
async def notify_endpoint(req: _NotificationRequest) -> JSONResponse:
    """M20 — HA-compatible notification endpoint.

    Accepts the HA notify.notify payload shape: {message, title?, data?}.
    Also accepts our extensions: urgency, source, data.classified.

    Behavior:
      - Validate the payload against NotificationRequest (Pydantic)
      - If urgency is omitted AND data.classified is missing: queue the
        raw notification; the subconscious will classify + announce on
        the next drain tick
      - If data.classified is present: trust it, queue with classification
      - Always returns {ok, id, queued_at} for immediate ack

    HA wiring example (configuration.yaml):
      notify:
        - name: reachy
          platform: rest
          resource: http://reachy-pi:8082/notify
          method: POST_JSON
          message_param_name: message
          title_param_name: title

    M49.1 — body now bound through the Pydantic model so the schema lands
    in `components/schemas`. Invalid bodies still surface as 400 with the
    legacy `{ok: false, error: "bad payload: ...", hint: "..."}` envelope
    via the `_notify_validation_handler` exception handler above.
    """
    from reachy_subconscious_expression_app.notifications import default_queue
    item = default_queue().enqueue(req)
    return JSONResponse({
        "ok": True,
        "id": item.id,
        "received_at": item.received_at,
        "pending": default_queue().stats()["pending"],
    })


@app.get("/notify/pending", tags=["notifications"], dependencies=_FAMILY)
async def notify_list_pending() -> JSONResponse:
    """M20 — debug: see what's queued."""
    from reachy_subconscious_expression_app.notifications import default_queue
    items = default_queue().peek_undelivered()
    return JSONResponse({
        "count": len(items),
        "items": [
            {"id": it.id, "received_at": it.received_at,
             "message": it.request.get("message"),
             "title": it.request.get("title"),
             "urgency": it.request.get("urgency"),
             "source": it.request.get("source")}
            for it in items
        ],
    })


@app.get("/notify/vocabulary", tags=["notifications"])
async def notify_vocabulary() -> JSONResponse:
    """Client discoverability — valid enum values for `urgency`, `intent`,
    `prosody`, and `mood_category` fields. Senders should query this once
    at start-up and validate locally so they don't get caught by the
    silent fallback when sending values the receiver doesn't accept."""
    from typing import get_args
    from reachy_subconscious_expression_app import notifications as _n
    out = {
        "urgency": list(get_args(_n.Urgency)),
        "intent": list(get_args(_n.NotifyIntent)),
        "prosody": list(get_args(_n.Prosody)),
    }
    if hasattr(_n, "MoodCategory"):
        out["mood_category"] = list(get_args(_n.MoodCategory))
    return JSONResponse(out)


@app.get("/notify/queue_backend", tags=["notifications"])
async def notify_queue_backend() -> JSONResponse:
    """Introspection — which queue implementation is live (JSONL or MQTT)?

    Closes an M20.5 observability gap: env-based picker selects MQTT when
    MQTT_HOST is set + connects successfully, else falls back to JSONL.
    Callers should be able to verify which path is live without reading
    server logs."""
    import os
    from reachy_subconscious_expression_app.notifications import default_queue
    q = default_queue()
    backend = type(q).__name__
    return JSONResponse({
        "backend": backend,
        "kind": "mqtt" if "MQTT" in backend else "jsonl",
        "mqtt_host_env_set": bool(os.environ.get("MQTT_HOST")),
        "jsonl_path": str(getattr(q, "path", "")),
    })


@app.get("/mqtt/status", tags=["notifications"], dependencies=_FAMILY)
async def mqtt_subscriber_status() -> JSONResponse:
    """M20.14.3 — read-only status of the inbound MQTT event-bus subscriber.

    When the subscriber is running in THIS process (subconscious co-hosted
    with the WebUI), reports the live snapshot: configured topics, the
    per-source throttle window, lifetime counters, and the last few events
    per topic pattern. When no subscriber is live (WebUI running standalone,
    or REACHY_MQTT_SUB_TOPICS unset), degrades to reporting the configured
    env so callers can still see what *would* be subscribed.

    The full WebUI tab (topics + per-topic event log rendered in HTML) is a
    follow-up; this JSON endpoint is the read-only surface for M20.14.3.
    """
    import os as _os
    from reachy_subconscious_expression_app.notifications_mqtt_sub import (
        active_subscriber,
        parse_topic_map,
        ADAPTERS,
        sub_host,
        sub_throttle_s,
    )
    sub = active_subscriber()
    if sub is not None:
        return JSONResponse({"running": True, **sub.status()})
    # Degraded: no live subscriber in this process. Report config only.
    topic_map = parse_topic_map(_os.environ.get("REACHY_MQTT_SUB_TOPICS"))
    return JSONResponse({
        "running": False,
        "connected": False,
        "host": sub_host(),
        "throttle_s": sub_throttle_s(),
        "topics": [
            {"pattern": pat, "adapter": adapter}
            for pat, adapter in topic_map.items()
        ],
        "adapters_available": sorted(ADAPTERS.keys()),
        "counts": {},
        "recent": {},
        "note": (
            "No subscriber running in this process. If the subconscious is "
            "a separate process, its subscriber's live counters are not "
            "visible here; this reflects REACHY_MQTT_SUB_TOPICS only."
        ),
    })


# ---------- M49.5 — primitive + mood catalog ----------------------------
#
# Closes critic 5 of the wave-9 fan-out: "20 dances + 81 emotion
# primitives + V/A/E mood model — the project's actual content
# vocabulary — are not addressable over HTTP." Before this, the only
# way to discover valid primitive names was to read source or scrape
# the WebUI HTML. Now HA automation authors, agents, and the future
# /express family can introspect the live catalog with one GET.

class PrimitiveCatalogEntry(BaseModel):
    """One entry in the GET /primitives `dances` or `emotions` list."""
    name: str
    description: str
    mood_category: str | None = None


class PrimitiveCatalogCounts(BaseModel):
    """Shape of the `counts` field — three integer totals."""
    dances: int
    emotions: int
    mood_categories: int


class PrimitiveCatalogResponse(BaseModel):
    """Shape of GET /primitives."""
    counts: PrimitiveCatalogCounts
    mood_categories: list[str]
    dances: list[PrimitiveCatalogEntry]
    emotions: list[PrimitiveCatalogEntry]


class PrimitiveByMoodEntry(BaseModel):
    """One entry in the GET /primitives/by_mood/{category} list."""
    name: str
    kind: str  # "dance" or "emotion"
    description: str


class PrimitiveByMoodResponse(BaseModel):
    """Shape of GET /primitives/by_mood/{category}."""
    mood_category: str
    count: int
    primitives: list[PrimitiveByMoodEntry]


def _primary_mood_category(name: str) -> str | None:
    """Return the first (primary) mood category tagged for `name`, or None."""
    from reachy_subconscious_expression_app.primitive_tags import categories_for
    cats = categories_for(name)
    return cats[0] if cats else None


@app.get("/primitives", tags=["primitives"], response_model=PrimitiveCatalogResponse)
async def primitives_catalog() -> JSONResponse:
    """Machine-readable catalog of every dance + emotion primitive plus the
    12 M4 mood categories. Senders should query this at start-up and pick
    names from it instead of hard-coding strings the receiver may not have.

    Per-primitive `description` comes from the dance/emotion library; if
    empty it's returned as the empty string (never omitted). Per-primitive
    `mood_category` is the primary (first) category from the M27 tags table,
    or null if the primitive is untagged.
    """
    from reachy_subconscious_expression_app.primitives import default_registry
    from reachy_subconscious_expression_app.primitive_tags import CATEGORIES

    reg = default_registry()
    dances_sorted = sorted(reg.dances().values(), key=lambda p: p.name)
    emos_sorted = sorted(reg.emotions().values(), key=lambda p: p.name)

    dances_payload = [
        {"name": p.name,
         "description": p.description or "",
         "mood_category": _primary_mood_category(p.name)}
        for p in dances_sorted
    ]
    emos_payload = [
        {"name": p.name,
         "description": p.description or "",
         "mood_category": _primary_mood_category(p.name)}
        for p in emos_sorted
    ]
    mood_categories = list(CATEGORIES)

    return JSONResponse({
        "counts": {
            "dances": len(dances_payload),
            "emotions": len(emos_payload),
            "mood_categories": len(mood_categories),
        },
        "mood_categories": mood_categories,
        "dances": dances_payload,
        "emotions": emos_payload,
    })


@app.get("/primitives/by_mood/{category}", tags=["primitives"],
         response_model=PrimitiveByMoodResponse,
         responses={404: _ERR_404})
async def primitives_by_mood(category: str) -> JSONResponse:
    """Subset of the catalog tagged with the given mood category. Convenience
    wrapper around `primitives_for(category)` — filtered to names that
    actually exist in the live registry, with kind + description attached.

    Unknown category → 404 with the list of valid categories so the client
    can self-correct.
    """
    from reachy_subconscious_expression_app.primitives import default_registry
    from reachy_subconscious_expression_app.primitive_tags import (
        CATEGORIES, primitives_for,
    )

    if category not in CATEGORIES:
        return JSONResponse(
            {"ok": False,
             "error": (f"unknown mood category {category!r}; "
                       f"valid: {list(CATEGORIES)}")},
            status_code=404,
        )

    reg = default_registry()
    all_primitives = reg.all()
    names_in_category = primitives_for(category)  # type: ignore[arg-type]
    items = [
        {"name": n, "kind": all_primitives[n].kind,
         "description": all_primitives[n].description or ""}
        for n in sorted(names_in_category) if n in all_primitives
    ]
    return JSONResponse({
        "mood_category": category,
        "count": len(items),
        "primitives": items,
    })


@app.post("/pre_prompts/consume", tags=["notifications"], dependencies=_FAMILY)
async def pre_prompts_consume() -> JSONResponse:
    """Conv-app side of the M21.5 silent-signal pattern: read + clear any
    pending pre-prompt entries (silent low/medium notifications that should
    surface as context in the next conversation rather than as TTS).

    DESTRUCTIVE: returns the entries AND removes them from the file in one
    call, so the conv app can poll on session start without double-consuming.
    Returns `{count, entries, prompt_block}` — prompt_block is a formatted
    string ready to splice into a system prompt."""
    from reachy_subconscious_expression_app.notifications import (
        consume_pre_prompt, format_pre_prompt_block,
    )
    entries = consume_pre_prompt()
    return JSONResponse({
        "count": len(entries),
        "entries": entries,
        "prompt_block": format_pre_prompt_block(entries) if entries else "",
    })


@app.post("/notify/mark_delivered", tags=["notifications"], dependencies=_FAMILY,
          responses={404: _ERR_404})
async def notify_mark_delivered(id: str = Form(...)) -> JSONResponse:
    """M20 — let the subconscious mark a notification as delivered after it
    speaks it. Idempotent; returns false if id already delivered or missing.
    Auto-ACKs non-urgent ones; urgent (high/critical) still need
    `/notify/ack` to fully clear."""
    from reachy_subconscious_expression_app.notifications import default_queue
    changed = default_queue().mark_delivered(id)
    return JSONResponse({"ok": True, "changed": changed})


@app.post("/notify/ack", tags=["notifications"], dependencies=_FAMILY,
          responses={404: _ERR_404})
async def notify_ack(id: str = Form(...)) -> JSONResponse:
    """M21 — explicit acknowledgment for urgent notifications. The LLM
    (via the `mark_notification_delivered` tool) or the user calls this
    once the urgent notification has been acted on; the subconscious
    will stop re-announcing it on subsequent idle ticks."""
    from reachy_subconscious_expression_app.notifications import default_queue
    changed = default_queue().mark_acknowledged(id)
    return JSONResponse({"ok": True, "acknowledged": changed})


# ---- M21 fix — snooze routes (pragmatic dismissal without full ACK) -----
#
# `/notify/snooze/{id}` hides one notification from peek_due_for_announce
# for the snooze window (default 1h). `/notify/snooze_all` silences every
# pending/unACKed notification for the window (default 30min).
# File-backed at `/tmp/reachy-notify-snooze.json`; entries expire
# automatically (filtered on every read).

@app.post("/notify/snooze/{id}", tags=["notifications"], dependencies=_FAMILY,
          responses={422: _ERR_400})
async def notify_snooze(
    id: str,
    req: _SnoozeRequest = Body(default_factory=_SnoozeRequest),
) -> JSONResponse:
    """M21 fix — snooze a single notification id for `seconds` (default
    1h). Snoozed ids are filtered from `peek_due_for_announce` until the
    snooze_until epoch passes."""
    from datetime import datetime, timezone
    from reachy_subconscious_expression_app.notifications import (
        DEFAULT_SNOOZE_S, snooze_notification,
    )
    seconds = req.seconds if req.seconds is not None else DEFAULT_SNOOZE_S
    until = snooze_notification(id, seconds=seconds)
    return JSONResponse({
        "ok": True,
        "id": id,
        "snooze_until": until,
        "snooze_until_iso": datetime.fromtimestamp(until, tz=timezone.utc).isoformat(),
        "seconds": seconds,
    })


@app.post("/notify/snooze_all", tags=["notifications"], dependencies=_FAMILY,
          responses={422: _ERR_400})
async def notify_snooze_all(
    req: _SnoozeRequest = Body(default_factory=_SnoozeRequest),
) -> JSONResponse:
    """M21 fix — snooze every currently-due notification for `seconds`
    (default 30min). Returns `{snoozed: count, until: iso}`."""
    from datetime import datetime, timezone
    from reachy_subconscious_expression_app.notifications import (
        DEFAULT_SNOOZE_ALL_S, snooze_all_pending,
    )
    seconds = req.seconds if req.seconds is not None else DEFAULT_SNOOZE_ALL_S
    count, until = snooze_all_pending(seconds=seconds)
    return JSONResponse({
        "ok": True,
        "snoozed": count,
        "until": until,
        "until_iso": datetime.fromtimestamp(until, tz=timezone.utc).isoformat(),
        "seconds": seconds,
    })


# ---- M20.8 — quiet-mode routes ------------------------------------------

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


@app.post("/notify/quiet", tags=["notifications"], dependencies=_FAMILY,
          responses={400: _ERR_400, 422: _ERR_400})
async def notify_quiet_enable(
    req: _QuietRequest = Body(default_factory=_QuietRequest),
) -> JSONResponse:
    """M20.8 — enable/extend quiet mode. Body `{seconds?: int}`. Defaults
    to DEFAULT_QUIET_WINDOW_S (1800 = 30 min) when `seconds` is omitted or
    the body is empty. Quiet mode causes the drainer to skip non-critical
    notifications + batch them into one summary announcement when the
    window expires.

    Critical urgency ALWAYS bypasses quiet mode.

    M49.1 — `req` is bound through `QuietRequest` so the requestBody schema
    lands in `components/schemas`. `seconds` is constrained to `>= 1` via
    the model; invalid values surface as 422 from the schema layer.
    """
    from reachy_subconscious_expression_app.auto_quiet import record_quiet_source
    from reachy_subconscious_expression_app.notifications import (
        DEFAULT_QUIET_WINDOW_S, set_quiet_window,
    )
    seconds = req.seconds if req.seconds is not None else DEFAULT_QUIET_WINDOW_S
    set_quiet_window(seconds)
    # M50.2 — stamp source="manual" so the auto-quiet controller honors
    # its cooldown and the WebUI can label this window as user-toggled.
    record_quiet_source("manual")
    payload = _quiet_status_payload()
    payload["ok"] = True
    return JSONResponse(payload)


@app.delete("/notify/quiet", tags=["notifications"], dependencies=_FAMILY)
async def notify_quiet_disable() -> JSONResponse:
    """M20.8 — clear quiet mode immediately. Any non-critical notifications
    that accumulated during the window will be delivered (or batched on the
    next tick, depending on count) per the drainer's normal logic."""
    from reachy_subconscious_expression_app.auto_quiet import record_quiet_source
    from reachy_subconscious_expression_app.notifications import clear_quiet_mode
    cleared = clear_quiet_mode()
    # M50.2 — a DELETE is also a manual action; mark the cooldown so the
    # auto-quiet controller doesn't immediately re-activate a window the
    # user just cleared.
    record_quiet_source("manual")
    payload = _quiet_status_payload()
    payload["ok"] = True
    payload["cleared"] = cleared
    return JSONResponse(payload)


@app.get("/notify/quiet", tags=["notifications"], dependencies=_FAMILY)
async def notify_quiet_status() -> JSONResponse:
    """M20.8 — current quiet-mode state for the WebUI countdown panel."""
    return JSONResponse(_quiet_status_payload())


# ---- M20.9 — LLM-summarised batch toggle --------------------------------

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


@app.get("/notify/batch_summary_llm", tags=["notifications"], dependencies=_FAMILY)
async def notify_batch_summary_llm_status() -> JSONResponse:
    """M20.9 — current state of the LLM-summarised-batch toggle."""
    return JSONResponse(_batch_summary_llm_payload())


@app.post("/notify/batch_summary_llm", tags=["notifications"], dependencies=_FAMILY,
          responses={422: _ERR_400})
async def notify_batch_summary_llm_set(
    req: _BatchSummaryLLMRequest,
) -> JSONResponse:
    """M20.9 — explicitly set the LLM-summarised-batch toggle.

    Body `{"active": true|false}` — required as of M49.1. The previous
    "no body = default to enable" behaviour silently hid intent from the
    UI (a sender that forgot the body still flipped the toggle on); a
    missing body now surfaces as 422 from the schema layer. To revert to
    the on-default, send `{"active": true}` explicitly or use DELETE.
    """
    from reachy_subconscious_expression_app.notifications import (
        set_batch_summary_llm,
    )
    set_batch_summary_llm(req.active)
    payload = _batch_summary_llm_payload()
    payload["ok"] = True
    return JSONResponse(payload)


@app.delete("/notify/batch_summary_llm", tags=["notifications"], dependencies=_FAMILY)
async def notify_batch_summary_llm_clear() -> JSONResponse:
    """M20.9 — revert the LLM-summarised-batch toggle to its default by
    deleting the override file."""
    from reachy_subconscious_expression_app.notifications import (
        clear_batch_summary_llm,
    )
    cleared = clear_batch_summary_llm()
    payload = _batch_summary_llm_payload()
    payload["ok"] = True
    payload["cleared"] = cleared
    return JSONResponse(payload)


# ---- M20.10 — intro attention pool toggle --------------------------------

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


@app.get("/notify/intro_pool_mode", tags=["expression"], dependencies=_FAMILY)
async def notify_intro_pool_mode_status() -> JSONResponse:
    """M20.10 — current intro-attention-pool mode (fixed/by_source/random_pool)."""
    return JSONResponse(_intro_pool_mode_payload())


@app.post("/notify/intro_pool_mode", tags=["expression"], dependencies=_FAMILY,
          responses={422: _ERR_400})
async def notify_intro_pool_mode_set(
    req: _IntroPoolModeRequest,
) -> JSONResponse:
    """M20.10 — set the intro-attention-pool mode.

    Body `{"mode": "fixed"|"by_source"|"random_pool"}`.

    M49.1 — `mode` is constrained at the schema layer via the
    `IntroPoolModeRequest` model; invalid / missing modes surface as 422
    from FastAPI's body validation instead of a custom 400. The schema
    enumerates the valid modes so external clients catch this locally.
    """
    from reachy_subconscious_expression_app.notifications import (
        set_intro_pool_mode,
    )
    set_intro_pool_mode(req.mode)
    payload = _intro_pool_mode_payload()
    payload["ok"] = True
    return JSONResponse(payload)


@app.delete("/notify/intro_pool_mode", tags=["expression"], dependencies=_FAMILY)
async def notify_intro_pool_mode_clear() -> JSONResponse:
    """M20.10 — revert the intro-pool mode to its default (by_source) by
    deleting the override file."""
    from reachy_subconscious_expression_app.notifications import (
        clear_intro_pool_mode,
    )
    cleared = clear_intro_pool_mode()
    payload = _intro_pool_mode_payload()
    payload["ok"] = True
    payload["cleared"] = cleared
    return JSONResponse(payload)


# Credentials tab is ADMIN — even a read of the page exposes which env-var
# keys are configured; coupled with `/credentials/set` it forms the
# credential-management surface that critic 4 flagged as highest-risk.
@app.get("/credentials", response_class=HTMLResponse, tags=["webui"],
         dependencies=_ADMIN)
async def credentials_tab(request: Request) -> HTMLResponse:
    """M16 — manage env-var credentials (known + custom).

    Strictly write-only by policy: the server never sends stored values
    back to the browser. The UI shows whether a key is set + its length
    only. Operators rotate by writing a new value (overwrite) or by
    clearing the row.
    """
    from reachy_subconscious_expression_app.credentials import (
        list_credentials, list_custom_credentials, DEFAULT_ENV_FILE,
    )
    return _render(
        request, "credentials",
        credentials=list_credentials(),
        custom_credentials=list_custom_credentials(),
        env_path=str(DEFAULT_ENV_FILE),
    )


@app.post("/credentials/set", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def credentials_set(key: str = Form(...), value: str = Form(...)) -> JSONResponse:
    """M16 — write a credential into the .env file.

    Accepts any key that passes :func:`is_safe_key` (regex shape +
    blocklist of process-execution hijack vectors like PATH/LD_PRELOAD).
    Known keys get rich UI; custom keys land in the 'custom' section.
    """
    from reachy_subconscious_expression_app.credentials import is_safe_key, write_env_file
    if not is_safe_key(key):
        return JSONResponse(
            {"ok": False, "error": f"unsafe credential key {key!r}",
             "hint": "Keys must match ^[A-Z_][A-Z0-9_]*$ and not be in the "
                     "blocklist (PATH/LD_PRELOAD/HOME/etc.)."},
            status_code=400,
        )
    try:
        changed = write_env_file({key: value})
    except ValueError as e:
        return JSONResponse(
            {"ok": False, "error": str(e),
             "hint": "Strip newlines from the value or use a different secret."},
            status_code=400,
        )
    return JSONResponse({
        "ok": True, "key": key, "changed": changed,
        "note": "Restart the WebUI / conv-app to pick up the new value (process reads env at startup).",
    })


@app.post("/credentials/clear", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def credentials_clear(key: str = Form(...)) -> JSONResponse:
    """M16 — remove a key from the .env file. Same safe-key gate as set."""
    from reachy_subconscious_expression_app.credentials import is_safe_key, write_env_file
    if not is_safe_key(key):
        return JSONResponse(
            {"ok": False, "error": f"unsafe credential key {key!r}"},
            status_code=400,
        )
    changed = write_env_file({key: None})
    return JSONResponse({"ok": True, "key": key, "removed": changed > 0})


# Agents tab is ADMIN — it exposes hermes URL + key-present flag and
# offers /agents/select + /agents/submit which can drive arbitrary tool
# calls through the LLM.
@app.get("/agents", response_class=HTMLResponse, tags=["webui"],
         dependencies=_ADMIN)
async def agents_tab(request: Request) -> HTMLResponse:
    """M34 — pluggable background AI agents (none / hermes)."""
    from reachy_subconscious_expression_app.agents import registry as ag_reg
    from reachy_subconscious_expression_app.agents.hermes import (
        HERMES_URL_ENV, HERMES_KEY_ENV, hermes_url,
    )
    import os as _os
    return _render(
        request, "agents",
        agents=ag_reg.list_agents(),
        hermes_url=hermes_url() or "",
        hermes_key_present=bool(_os.environ.get(HERMES_KEY_ENV)),
        url_env=HERMES_URL_ENV,
        key_env=HERMES_KEY_ENV,
    )


@app.post("/agents/select", tags=["admin"], dependencies=_ADMIN)
async def agents_select(name: str = Form(...)) -> JSONResponse:
    from reachy_subconscious_expression_app.agents import registry as ag_reg
    ok = ag_reg.set_selected(name)
    return JSONResponse({"ok": ok, "name": name})


@app.post("/agents/enabled", tags=["admin"], dependencies=_ADMIN)
async def agents_enabled(name: str = Form(...), enabled: str = Form(...)) -> JSONResponse:
    from reachy_subconscious_expression_app.agents import registry as ag_reg
    want = enabled.lower() in ("1", "true", "on", "yes")
    ok = ag_reg.set_enabled(name, want)
    return JSONResponse({"ok": ok, "name": name, "enabled": want})


@app.post("/agents/submit", tags=["admin"], dependencies=_ADMIN,
          responses={400: _ERR_400})
async def agents_submit(input: str = Form(...),
                         session_id: str = Form("")) -> JSONResponse:
    """M34 — fire a one-shot agent run against the currently-selected agent.
    Returns the run handle immediately; doesn't drive to completion (the
    completion handler is meant to run in the subconscious thread)."""
    from reachy_subconscious_expression_app.agents import registry as ag_reg
    agent = ag_reg.selected_agent()
    try:
        handle = await agent.submit(input=input,
                                     session_id=session_id or None)
    except Exception as e:
        return JSONResponse(
            {"ok": False, "agent": agent.name, "error": str(e)},
            status_code=400,
        )
    return JSONResponse({
        "ok": True,
        "agent": agent.name,
        "run_id": handle.run_id,
        "initial_status": handle.initial_status,
        "submitted_at": handle.submitted_at,
    })


@app.get("/skills", response_class=HTMLResponse, tags=["webui"],
         dependencies=_FAMILY)
async def skills_tab(request: Request) -> HTMLResponse:
    """List discovered markdown skills + any load errors."""
    from reachy_subconscious_expression_app.skills_registry import SkillRegistry
    reg = SkillRegistry()
    return _render(
        request, "skills",
        skills=reg.all(),
        errors=reg.errors(),
    )


# /skills/{name} GET is a read of markdown content — family-tier per the
# matrix's "every other GET" rule (tagged admin in OpenAPI for grouping,
# but the actual sensitivity is family).
@app.get("/skills/{name}", tags=["admin"], dependencies=_FAMILY,
         responses={404: _ERR_404})
async def skills_get_body(name: str) -> JSONResponse:
    """Return the full markdown body of a skill — what the LLM gets when
    it calls `invoke_skill(name)`. The WebUI uses this to preview."""
    from reachy_subconscious_expression_app.skills_registry import SkillRegistry
    body = SkillRegistry().body_for_llm(name)
    if body is None:
        return JSONResponse({"ok": False, "error": f"unknown skill {name!r}"},
                             status_code=404)
    return JSONResponse({"ok": True, "name": name, "body": body})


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


# ---------- guardian sleep/wake (M8) -------------------------------------

@app.post("/sleep", tags=["control"], dependencies=_FAMILY,
          responses={500: {"model": ErrorResponse, "description": "Guardian request file write failed."}})
async def request_sleep(reason: str = Form("webui")) -> JSONResponse:
    """Signal the guardian to sleep by writing the ``sleep`` verb to the shared
    control channel.

    The WebUI is a sidecar with no motor handle, so it never sleeps the robot
    directly — it writes a verb to ``live_contracts.write_guardian_request`` (the
    same atomic, env-overridable [REACHY_GUARDIAN_REQUEST_FILE] contract the M59+
    verbs use) and the guardian poll-loop runs the goto_sleep path. ``reason`` is
    echoed back to the operator; the guardian tags its own transition reason from
    the bare verb (single-line payload — the poll-loop's reason falls back to
    "request")."""
    try:
        ok = live_contracts.write_guardian_request(live_contracts.VERB_SLEEP)
        if not ok:
            raise RuntimeError("write_guardian_request returned False")
        log.info("sleep request written (reason=%s)", reason)
        return JSONResponse({"ok": True, "action": "sleep", "reason": reason})
    except Exception as e:
        log.exception("sleep request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ---------- M59.4 / M59.5 — e-stop control verbs -------------------------
#
# Two destructive controls that SIGNAL the guardian rather than touching
# hardware here: the WebUI writes a verb to the shared control channel
# (live_contracts.write_guardian_request) and the guardian poll-loop
# executes it. The WebUI is a sidecar with no motor handle, so it must
# never disable motors / kill the conv process directly.
#
# Auth tier: FAMILY, matching the /sleep + /wake controls (same control
# channel, same "operator in the room" trust model). See the report note
# — these are destructive enough that an operator may want to promote them
# to ADMIN; flip `_TERMINATE_TIER` to `_ADMIN` if so.
_TERMINATE_TIER = _FAMILY


@app.post("/control/terminate_motors", tags=["control"],
          dependencies=_TERMINATE_TIER,
          responses={500: {"model": ErrorResponse,
                           "description": "Guardian request file write failed."}})
async def control_terminate_motors() -> JSONResponse:
    """M59.4 — signal the guardian to disable motors NOW (no goto_sleep
    animation). Writes the `kill_motors` verb to the shared control channel;
    the guardian executes it. The WebUI never touches motors directly."""
    try:
        ok = live_contracts.write_guardian_request(live_contracts.VERB_KILL_MOTORS)
        if not ok:
            raise RuntimeError("write_guardian_request returned False")
        log.info("control: terminate_motors verb written")
        return JSONResponse({"ok": True, "verb": live_contracts.VERB_KILL_MOTORS})
    except Exception as e:
        log.exception("terminate_motors request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/control/terminate_conversation", tags=["control"],
          dependencies=_TERMINATE_TIER,
          responses={500: {"model": ErrorResponse,
                           "description": "Guardian request file write failed."}})
async def control_terminate_conversation() -> JSONResponse:
    """M59.5 — signal the guardian to kill the conv LLM process and re-arm
    the wake word. Writes the `terminate_conv` verb to the shared control
    channel; the guardian executes it. The WebUI never kills the process
    directly."""
    try:
        ok = live_contracts.write_guardian_request(live_contracts.VERB_TERMINATE_CONV)
        if not ok:
            raise RuntimeError("write_guardian_request returned False")
        log.info("control: terminate_conversation verb written")
        return JSONResponse({"ok": True, "verb": live_contracts.VERB_TERMINATE_CONV})
    except Exception as e:
        log.exception("terminate_conversation request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ---------- M20: notifications API ---------------------------------------

# Curated short aphorism library — every notification chains an aphorism in
# a contrasting voice (the "transition to another voice for some philosophical
# aphorism" feature). Voices are picked from PIPER_VOICES with a different
# choice from the notification voice.
_APHORISMS = [
    "What we know is a drop. What we don't know is an ocean.",
    "The unexamined life is not worth living.",
    "Time is the most precious thing a person can spend.",
    "The mind is not a vessel to be filled, but a fire to be kindled.",
    "Be the change you wish to see.",
    "Every act of attention is an act of love.",
    "Knowledge speaks. Wisdom listens.",
    "We are what we repeatedly do.",
    "He who has a why to live can bear almost any how.",
    "The only true wisdom is in knowing you know nothing.",
]


@app.post("/notify/narrator", tags=["expression"], dependencies=_FAMILY)
async def request_notify(
    title: str = Form(""),
    body: str = Form(...),
    urgency: str = Form("normal"),
    voice: str = Form(""),
) -> JSONResponse:
    """M22.5 — Post a narrator-style notification (announce + paired aphorism in
    a different voice). Distinct from `POST /notify` which is the HA-compatible
    M20 endpoint. Was previously also at `/notify` — moved here to resolve a
    duplicate-route collision."""
    import random
    import json as _json
    from pathlib import Path
    from reachy_subconscious_expression_app.queue import DesiresQueue
    from reachy_subconscious_expression_app.schema import MotionDesire
    from reachy_subconscious_expression_app.tts.engines import PIPER_VOICES

    primary_voice = (voice or "en_US-lessac-low").strip()
    # Pick a *different* voice for the aphorism.
    others = [v for v in PIPER_VOICES if v != primary_voice]
    aphorism_voice = random.choice(others) if others else primary_voice
    aphorism = random.choice(_APHORISMS)

    spoken = f"{title}. {body}" if title else body

    # Mix emotions + dances so notifications animate, not just sigh.
    notif_emotions = ["welcoming1", "enthusiastic1", "alert"] if urgency == "urgent" else \
                     ["welcoming1", "helpful1", "cheerful1"]
    notif_dances   = ["yeah_nod", "uh_huh_tilt", "headbanger_combo"] if urgency == "urgent" else \
                     ["simple_nod", "uh_huh_tilt", "side_glance_flick"]
    aph_emotions   = ["thoughtful1", "thoughtful2", "serenity1"]
    aph_dances     = ["pendulum_swing", "side_to_side_sway"]

    queue = DesiresQueue()
    notif_desire = MotionDesire(
        source="reaction", intent="alert" if urgency == "urgent" else "greet",
        primitives=[random.choice(notif_emotions + notif_dances)],
        intensity=0.7 if urgency == "urgent" else 0.5,
        announce_text=spoken,
        announce_engine="piper",
        announce_voice=primary_voice,
    )
    aph_desire = MotionDesire(
        source="ambient", intent="curious",
        primitives=[random.choice(aph_emotions + aph_dances)],
        intensity=0.4,
        announce_text=aphorism,
        announce_engine="piper",
        announce_voice=aphorism_voice,
    )
    queue.enqueue(notif_desire)
    queue.enqueue(aph_desire)

    # History log for the WebUI signals tab.
    # M51 — same persistent path the M20 notifications use, so the
    # narrator-history log survives Pi reboots like the rest of the queue.
    from reachy_subconscious_expression_app.notifications import DEFAULT_QUEUE_PATH
    history = DEFAULT_QUEUE_PATH
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("a") as f:
        f.write(_json.dumps({
            "ts": time.time(),
            "title": title, "body": body, "urgency": urgency,
            "primary_voice": primary_voice,
            "aphorism": aphorism, "aphorism_voice": aphorism_voice,
            "desire_ids": [str(notif_desire.id), str(aph_desire.id)],
        }) + "\n")

    log.info("/notify queued urgency=%s primary=%r aphorism_voice=%r",
             urgency, primary_voice, aphorism_voice)
    return JSONResponse({
        "ok": True,
        "queued": 2,
        "primary_voice": primary_voice,
        "aphorism": aphorism,
        "aphorism_voice": aphorism_voice,
    })


@app.post("/wake", tags=["control"], dependencies=_FAMILY,
          responses={500: {"model": ErrorResponse, "description": "Guardian request file write failed."}})
async def request_wake(reason: str = Form("webui")) -> JSONResponse:
    """Signal the guardian to wake by writing the ``wake`` verb to the shared
    control channel — mirrors :func:`request_sleep` (env-overridable atomic write
    via ``live_contracts.write_guardian_request``; the guardian poll-loop runs the
    wake path). ``reason`` is echoed back to the operator."""
    try:
        ok = live_contracts.write_guardian_request(live_contracts.VERB_WAKE)
        if not ok:
            raise RuntimeError("write_guardian_request returned False")
        log.info("wake request written (reason=%s)", reason)
        return JSONResponse({"ok": True, "action": "wake", "reason": reason})
    except Exception as e:
        log.exception("wake request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ---------- M71: WebUI simulation controls --------------------------------
#
# Two operator-convenience controls so the robot can be exercised without
# being in the room: simulate a wake-word hit, and inject a typed turn into
# the live conversation. Both SIGNAL the live processes (guardian / conv app)
# via the existing file contracts; the WebUI never drives motors or the mic.
# Auth tier: FAMILY, matching the other control routes.

@app.post("/simulate/wake", tags=["control"], dependencies=_FAMILY,
          responses={500: {"model": ErrorResponse,
                           "description": "Guardian request file write failed."}})
async def simulate_wake(model: str = Form("")) -> JSONResponse:
    """M71 — simulate a wake-word detection for ``model``, as if the mic heard
    it. Writes the ``simulate_wake:<model>`` verb to the shared control
    channel; the guardian's poll-loop runs the full wake path (persona switch
    + ack-flick + greet + conv start). An empty model lets the guardian pick
    its first armed model."""
    try:
        arg = (model or "").strip() or None
        ok = live_contracts.write_guardian_request(
            live_contracts.VERB_SIMULATE_WAKE, arg=arg)
        if not ok:
            raise RuntimeError("write_guardian_request returned False")
        log.info("simulate_wake verb written (model=%r)", arg)
        return JSONResponse({
            "ok": True,
            "verb": live_contracts.VERB_SIMULATE_WAKE,
            "model": arg,
        })
    except Exception as e:
        log.exception("simulate_wake request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/simulate/text", tags=["control"], dependencies=_FAMILY,
          responses={400: _ERR_400,
                     500: {"model": ErrorResponse,
                           "description": "Inject-file write failed."}})
async def simulate_text(text: str = Form(...),
                        role: str = Form("user")) -> JSONResponse:
    """M71 — deliver typed text to the live conversation as if spoken. Writes
    a JSONL line to the conv-inject inbox (``conv-inject.jsonl``) that the conv
    app tails. ``role`` defaults to ``"user"`` so the realtime LLM processes +
    responds (a real-time query); ``"system"`` injects a passive context note.

    See report: the conv-side tail consumer must honour ``role:"user"`` for the
    realtime response to fire end-to-end."""
    body = (text or "").strip()
    if not body:
        return JSONResponse({"ok": False, "error": "text must not be empty"},
                            status_code=400)
    role_norm = (role or "user").strip().lower()
    if role_norm not in ("user", "system"):
        role_norm = "user"
    try:
        from reachy_subconscious_expression_app.agents.completion_handler import (
            _inject_into_live_conv,
        )
        _inject_into_live_conv(body, role=role_norm)
        log.info("simulate_text injected (%d chars, role=%s)", len(body), role_norm)
        return JSONResponse({"ok": True, "role": role_norm, "chars": len(body)})
    except Exception as e:
        log.exception("simulate_text request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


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


@app.get("/guard/stream", tags=["control"], dependencies=_FAMILY,
         responses={403: {"model": ErrorResponse,
                          "description": "Guard mode is not engaged — stream refused."}})
async def guard_stream():
    """M86 — MJPEG live camera stream, gated on guard mode.

    PRIVACY GATE: before yielding ANY bytes we read the guardian state; if
    it's missing or ``guard_mode_engaged`` is not True we return 403 with a
    JSON body and never open the frame generator (no frame can leak). When
    engaged we return a ``multipart/x-mixed-replace`` stream whose generator
    re-checks guard mode every frame and ends the stream the instant it is
    disengaged."""
    if not _guard_mode_engaged():
        return JSONResponse(
            {"ok": False, "error": "guard mode not engaged"}, status_code=403)
    return StreamingResponse(
        _guard_frame_generator(),
        media_type=f"multipart/x-mixed-replace; boundary={_GUARD_STREAM_BOUNDARY}",
    )


@app.get("/guard/status", tags=["control"], dependencies=_FAMILY)
async def guard_status() -> JSONResponse:
    """M86 — whether the guard-mode camera stream is available right now.

    Read by the Signals "Guard" view so it can show the live feed only when
    guard mode is engaged. FAMILY tier, matching ``/guard/stream``."""
    return JSONResponse({"guard_mode_engaged": _guard_mode_engaged()})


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


# ---- M20.12 — per-notification LLM brief mode toggle --------------------
#
# Mirrors the M20.9 batch_summary_llm shape. When ON (default), each
# notification's spoken text is rephrased by the expression LLM into a
# ≤140-char brief before TTS. The drainer reads `interpret_mode_active()`
# directly via the file-backed toggle; these routes are just the WebUI
# affordance. Registered at the bottom of the module so concurrent agents
# landing neighbouring edits on the M20.x route blocks don't collide —
# the FastAPI route table doesn't care about source order.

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


@app.get("/notify/interpret_mode", tags=["notifications"])
async def notify_interpret_mode_status() -> JSONResponse:
    """M20.12 — current state of the per-notification LLM brief-mode toggle."""
    return JSONResponse(_interpret_mode_payload())


@app.post("/notify/interpret_mode", tags=["notifications"],
          responses={422: _ERR_400})
async def notify_interpret_mode_set(
    req: _InterpretModeRequest,
) -> JSONResponse:
    """M20.12 — explicitly set the per-notification LLM brief-mode toggle.

    Body `{"active": true|false}` — required. When ON (default), each
    notification's spoken text is run through the expression LLM to
    produce a ≤140-char brief rephrase before TTS. Falls back silently to
    the original spoken_announcement on any LLM failure.
    """
    from reachy_subconscious_expression_app.notifications import (
        set_interpret_mode,
    )
    set_interpret_mode(req.active)
    payload = _interpret_mode_payload()
    payload["ok"] = True
    return JSONResponse(payload)


@app.delete("/notify/interpret_mode", tags=["notifications"])
async def notify_interpret_mode_clear() -> JSONResponse:
    """M20.12 — revert the per-notification LLM brief-mode toggle to its
    default by deleting the override file."""
    from reachy_subconscious_expression_app.notifications import (
        clear_interpret_mode,
    )
    cleared = clear_interpret_mode()
    payload = _interpret_mode_payload()
    payload["ok"] = True
    payload["cleared"] = cleared
    return JSONResponse(payload)

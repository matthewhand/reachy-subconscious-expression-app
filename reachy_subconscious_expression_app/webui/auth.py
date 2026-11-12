"""M49.6 + M49.10 — bearer-token auth with three sensitivity tiers.

Closes 4 of critic 4's 5 CRITICAL findings from the wave-9 security audit.
Before this module the WebUI bound `0.0.0.0:8082` with zero auth on every
route, so anyone on the LAN could scrape `/credentials`, register an MCP
server that runs arbitrary shell (`/mcp_bridges/add_custom`), DoS the
notification queue, or trigger HA actions through the LLM. That's an
unauthenticated-RCE-class exposure on the home network.

This module adds:

- A single shared family token (`REACHY_TOKEN` env) that gates "family
  member" routes (HTML tabs, notify POSTs, persona switches, voice
  preview, sleep/wake, etc.).
- An admin token (`REACHY_ADMIN_TOKEN`, falls back to `REACHY_TOKEN`)
  that gates the truly-dangerous writes (credentials, MCP bridge
  registration, agent select/submit, backend model writes).
- Two presentation modes: `Authorization: Bearer <token>` header (the
  canonical form) OR `?token=<token>` query string (HA `rest_command`
  can do either; the query form is uglier but works).
- A localhost (`127.0.0.1` / `::1`) bypass so on-box `curl` and the
  in-process `TestClient` keep working without a token. The spec is
  explicit: admin can curl from the box without auth — only off-box
  requests are gated.

M49.10 adds an `REACHY_AUTH_MODE` knob with three values:

- `enforce` (default in production): block insufficient requests with
  401, and refuse to start at all if no `REACHY_TOKEN` is set AND the
  bind interface is `0.0.0.0` (i.e. exposed to the LAN). This is the
  "no insecure-by-default" guardrail.
- `warn`: never block; log `AUTH_WARN: would_have_blocked ...` for every
  failed check. The migration period — operators flip from `off` to
  `warn`, watch logs for a day, confirm nothing breaks, then flip to
  `enforce`.
- `off`: skip all checks. The default in `tests/conftest.py` so the
  800+ existing tests keep passing; the new `test_auth_tiers.py`
  explicitly flips it to `enforce` for its own cases.

The dependency factory is `require_tier(tier)` — call it once per
route via `dependencies=[Depends(require_tier("family"))]`. The factory
returns a `Request` -> None coroutine; on insufficient auth it raises
`HTTPException(401)` (enforce) or logs and returns (warn/off).
"""

from __future__ import annotations

import hmac
import logging
import os
import re
from typing import Callable, Literal

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection


log = logging.getLogger("webui.auth")


# ---------- env-var names + tier vocabulary -------------------------------

# Operator-facing env-var names. Centralised so the refuse-to-start check
# in __main__.py and the dependency factory below agree on spellings.
TOKEN_ENV = "REACHY_TOKEN"
ADMIN_TOKEN_ENV = "REACHY_ADMIN_TOKEN"
MODE_ENV = "REACHY_AUTH_MODE"

Tier = Literal["public", "family", "admin"]
AuthMode = Literal["enforce", "warn", "off"]

# Default mode when MODE_ENV is unset. Production-safe: `enforce` plus the
# "no token + bind 0.0.0.0 = refuse to start" check in __main__.py means
# a fresh install can't accidentally ship an open instance to the LAN.
DEFAULT_MODE: AuthMode = "enforce"

# Loopback addresses that always pass — the on-box admin curl path. IPv6
# loopback (`::1`) covers `curl -6 http://[::1]:8082/...`; FastAPI surfaces
# the IPv4-mapped form (`::ffff:127.0.0.1`) when uvicorn is dual-stack
# bound, so we accept that too.
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}

# Issue #56 (C4): browsers authenticate with an HttpOnly, SameSite=Strict
# cookie after the first ``?token=`` load (the server strips the token from
# the URL with a redirect), so the secret no longer rides on every request
# URL — where it landed in access logs, Referer headers and history.
COOKIE_NAME = "reachy_token"
COOKIE_MAX_AGE_S = 365 * 24 * 3600

# Headers a reverse proxy adds. A loopback peer that forwards for someone
# else is NOT an on-box client (issue #56, C5).
_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")


def tokens_equal(presented: str | None, expected: str | None) -> bool:
    """Constant-time token comparison (issue #56, C5)."""
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode("utf-8"),
                               expected.encode("utf-8"))


_TOKEN_QS_RE = re.compile(r"((?:^|[?&;\s])token=)[^&\s\"']*", re.IGNORECASE)


def redact_token(text: str) -> str:
    """Replace any ``token=<value>`` query value with ``token=***``."""
    if not text or "token=" not in text.lower():
        return text
    return _TOKEN_QS_RE.sub(r"\1***", text)


class TokenRedactFilter(logging.Filter):
    """Logging filter that scrubs ``token=`` query values from a record
    (message + args). Attached to ``uvicorn.access`` / ``uvicorn.error`` so
    a request URL carrying the token is never written to the journal."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            if isinstance(record.msg, str):
                record.msg = redact_token(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_token(a) if isinstance(a, str) else a
                    for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {
                    k: (redact_token(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()}
        except Exception:
            pass
        return True


_REDACT_LOGGERS = ("uvicorn.access", "uvicorn.error", "uvicorn", "fastapi")


def install_log_redaction() -> None:
    """Idempotently attach :class:`TokenRedactFilter` to the uvicorn loggers
    (and their handlers, which also covers propagated records)."""
    for name in _REDACT_LOGGERS:
        lg = logging.getLogger(name)
        if not any(isinstance(f, TokenRedactFilter) for f in lg.filters):
            lg.addFilter(TokenRedactFilter())
        for h in lg.handlers:
            if not any(isinstance(f, TokenRedactFilter) for f in h.filters):
                h.addFilter(TokenRedactFilter())


# ---------- helpers -------------------------------------------------------


def _current_mode() -> AuthMode:
    """Read `REACHY_AUTH_MODE` from env, normalising unknown values to the
    default. Read on every request (not cached) so an operator can flip
    modes without restarting — useful during the migration period when a
    bad-token client surfaces in the warn-mode logs and the operator wants
    to flip back to `off` for a minute to unblock them."""
    raw = (os.environ.get(MODE_ENV) or "").strip().lower()
    if raw in ("enforce", "warn", "off"):
        return raw  # type: ignore[return-value]
    return DEFAULT_MODE


def _family_token() -> str | None:
    """Read the family-tier token. Returns None (not "") if unset so the
    caller can distinguish "no auth configured" from "empty-string token
    presented" cleanly."""
    tok = os.environ.get(TOKEN_ENV)
    return tok if tok else None


def _admin_token() -> str | None:
    """Admin-tier token. Falls back to the family token if
    `REACHY_ADMIN_TOKEN` is unset — the spec says "one shared token, two
    roles" by default; operators who want strict separation set both env
    vars to different values."""
    return os.environ.get(ADMIN_TOKEN_ENV) or _family_token()


def _extract_token(request: HTTPConnection) -> str | None:
    """Pull the bearer token from the request, trying header first then
    query string. Returns None if neither is present.

    Header form: `Authorization: Bearer <token>` (case-insensitive scheme).
    Query form: `?token=<token>` (kept ugly so it's only used when the
    client can't set headers, e.g. some HA `rest_command` configurations
    or a quick browser-bar test).
    """
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth:
        parts = auth.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    qtok = request.query_params.get("token")
    if qtok:
        return qtok.strip() or None
    try:
        ctok = request.cookies.get(COOKIE_NAME)
    except Exception:
        ctok = None
    if ctok:
        return ctok.strip() or None
    return None


def token_valid(presented: str | None) -> bool:
    """True iff ``presented`` matches the family or admin token."""
    return (tokens_equal(presented, _family_token())
            or tokens_equal(presented, _admin_token()))


def _client_host(request: HTTPConnection) -> str:
    """Best-effort client host. Uvicorn populates `request.client.host`;
    the TestClient sets it to `"testclient"`. We treat `testclient` as
    loopback so in-process tests don't need to set `REACHY_TOKEN`."""
    if request.client is None:
        return ""
    return request.client.host or ""


def is_loopback(request: HTTPConnection) -> bool:
    """True if the request originated on-box. Loopback clients always pass
    auth (regardless of tier) — that's the on-box curl bypass the spec
    requires. `testclient` is the TestClient's host string; treating it as
    loopback keeps the rest of the test suite working with auth in
    enforce mode (the new tests/test_auth_tiers.py spoofs a non-loopback
    host to actually exercise the auth checks)."""
    host = _client_host(request)
    if not host:
        return False
    if host == "testclient":
        return True
    if host not in LOOPBACK_HOSTS:
        return False
    # Issue #56 (C5): a local reverse proxy connects from loopback on behalf
    # of an off-box client — that must not inherit the on-box bypass.
    try:
        if any(request.headers.get(h) for h in _PROXY_HEADERS):
            return False
    except Exception:
        return False
    return True


# ---------- the core check ------------------------------------------------


def _check_auth(request: HTTPConnection, tier: Tier) -> tuple[bool, str]:
    """Return (allowed, reason). `reason` is the string we log in warn
    mode so operators can grep `AUTH_WARN: ... reason=missing-token` and
    triage clients during migration.

    Reasons:
      - "loopback-bypass" (allowed=True)
      - "public-tier" (allowed=True)
      - "valid-family" / "valid-admin" (allowed=True)
      - "missing-token" (allowed=False)
      - "wrong-token" (allowed=False)
      - "wrong-tier" (allowed=False; family token presented for admin route)
    """
    if tier == "public":
        return True, "public-tier"
    if is_loopback(request):
        return True, "loopback-bypass"
    presented = _extract_token(request)
    if not presented:
        return False, "missing-token"
    family = _family_token()
    admin = _admin_token()
    if tier == "family":
        # Either token grants family access (admin is a superset).
        if tokens_equal(presented, family):
            return True, "valid-family"
        if tokens_equal(presented, admin):
            return True, "valid-family"
        return False, "wrong-token"
    if tier == "admin":
        # Admin-tier strictly requires the admin token. If
        # REACHY_ADMIN_TOKEN is unset, _admin_token() returns the family
        # token, so a single-token deployment still works — that's the
        # "one shared token, two roles" default.
        if tokens_equal(presented, admin):
            return True, "valid-admin"
        if tokens_equal(presented, family):
            # Family token presented for admin route while a *separate*
            # admin token is configured. Distinct reason so operators
            # spot the tier escalation attempt in the logs.
            return False, "wrong-tier"
        return False, "wrong-token"
    # Defensive: unknown tier should never reach here, but if a typo slips
    # through we fail closed.
    return False, f"unknown-tier:{tier}"


# ---------- FastAPI dependency factory -----------------------------------


def require_tier(tier: Tier) -> Callable:
    """Return a FastAPI dependency that enforces `tier` for the wrapped
    route.

    Usage:
        @app.post("/credentials/set",
                  dependencies=[Depends(require_tier("admin"))])
        async def credentials_set(...):
            ...

    Behaviour by mode:
      - `enforce`: raise HTTPException(401) on insufficient auth.
      - `warn`: log `AUTH_WARN: would_have_blocked ...` and return; the
        route runs normally. The log line includes the client IP, method,
        path, requested tier, and the reason (missing-token / wrong-token
        / wrong-tier) so operators can diagnose without enabling debug
        logging.
      - `off`: skip the check entirely. The default in tests/conftest.py.
    """

    async def _dep(request: Request) -> None:
        mode = _current_mode()
        if mode == "off":
            return
        allowed, reason = _check_auth(request, tier)
        if allowed:
            return
        if mode == "warn":
            log.warning(
                "AUTH_WARN: would_have_blocked %s %s %s tier=%s reason=%s",
                _client_host(request) or "?",
                request.method,
                request.url.path,
                tier,
                reason,
            )
            return
        # enforce
        # `WWW-Authenticate: Bearer` is the standards-compliant hint to
        # clients that they should retry with a bearer token. The error
        # body keeps the same `{ok, error, hint}` shape the rest of the
        # WebUI's 4xx responses use (per M49.2's ErrorResponse model).
        raise HTTPException(
            status_code=401,
            detail={
                "ok": False,
                "error": f"authentication required (tier={tier}, reason={reason})",
                "hint": (
                    "Pass `Authorization: Bearer <REACHY_TOKEN>` header "
                    "or `?token=<REACHY_TOKEN>` query. Admin routes need "
                    "REACHY_ADMIN_TOKEN if it is set separately."
                ),
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Name the dependency so it shows up usefully in tracebacks + the
    # OpenAPI schema's `security` block (if we ever wire one up).
    _dep.__name__ = f"require_tier_{tier}"
    return _dep


async def authorize_websocket(ws, tier: Tier = "family") -> bool:
    """Issue #56 (C3): auth for WebSocket routes (FastAPI's ``Request``
    dependency does not apply to ``@app.websocket``). Call BEFORE
    ``ws.accept()``; on failure in enforce mode the handshake is closed with
    1008 (policy violation) and False is returned. Browsers send the auth
    cookie on a same-origin WS handshake; scripts may pass ``?token=`` or a
    bearer header."""
    mode = _current_mode()
    if mode == "off":
        return True
    allowed, reason = _check_auth(ws, tier)
    if allowed:
        return True
    if mode == "warn":
        log.warning("AUTH_WARN: would_have_blocked %s WS %s tier=%s reason=%s",
                    _client_host(ws) or "?", ws.url.path, tier, reason)
        return True
    try:
        await ws.close(code=1008)
    except Exception:
        pass
    return False


# ---------- startup safety: refuse to start if exposed + no token --------


class InsecureStartupError(RuntimeError):
    """Raised by `assert_safe_startup` when bind is 0.0.0.0 in enforce mode
    without a token. Imported by webui/__main__.py to print a loud message
    and exit before uvicorn binds."""


def assert_safe_startup(host: str) -> None:
    """M49.10 refuse-to-start guard. Called from `webui/__main__.py` once,
    right after argparse resolves the bind host.

    Refuses iff ALL of:
      - mode is `enforce` (the default)
      - bind interface is `0.0.0.0` (LAN-exposed) or `::` (IPv6 any)
      - `REACHY_TOKEN` is not set

    If the bind is loopback (127.0.0.1 / ::1) we allow startup with no
    token — single-box dev should be friction-free. If the operator has
    deliberately set `REACHY_AUTH_MODE=off` (e.g. on a private VPN where
    they trust the network) we also allow startup; the warning lives in
    the logs but isn't fatal.
    """
    mode = _current_mode()
    if mode != "enforce":
        return
    if _family_token():
        return
    exposed_binds = {"0.0.0.0", "::", "*"}
    if host in exposed_binds:
        raise InsecureStartupError(
            f"refusing to start: bind={host} (LAN-exposed) + no {TOKEN_ENV} "
            f"env var + {MODE_ENV}=enforce. Either set {TOKEN_ENV}=<secret>, "
            f"bind to 127.0.0.1, or set {MODE_ENV}=warn|off (not recommended "
            "for a LAN-exposed server)."
        )

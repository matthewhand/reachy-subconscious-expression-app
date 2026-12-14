"""HTTP middleware and validation handlers for the WebUI FastAPI server."""

from __future__ import annotations

import logging
import os
from typing import Iterable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from . import auth as _auth
from . import rate_limit as _rl

log = logging.getLogger("webui")

_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE"})

_RATE_LIMITED_PATHS = frozenset({
    "/notify",
    "/notify/ack",
    "/notify/mark_delivered",
})


def _cors_origins_from_env() -> list[str]:
    raw = os.environ.get("REACHY_CORS_ORIGINS", "")
    return [o.strip() for o in raw.split(",") if o.strip()]


class JSONContentTypeMiddleware(BaseHTTPMiddleware):
    """Reject non-JSON POST/PUT/DELETE bodies on non-exempt routes."""

    def __init__(self, app, *, form_exempt_paths: Iterable[str] = ()) -> None:
        super().__init__(app)
        self._form_exempt_paths = frozenset(form_exempt_paths)

    async def dispatch(self, request: Request, call_next):
        method = request.method.upper()
        if method not in _MUTATING_METHODS:
            return await call_next(request)
        if request.url.path in self._form_exempt_paths:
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


def _is_html_navigation(request: Request) -> bool:
    if request.method not in ("GET", "HEAD"):
        return False
    if request.url.path.startswith("/static"):
        return False
    mode = (request.headers.get("sec-fetch-mode") or "").lower()
    if mode and mode != "navigate":
        return False
    return "text/html" in (request.headers.get("accept") or "").lower()


class NotifyRateLimitMiddleware(BaseHTTPMiddleware):
    """Per-(source, ip) sliding window on /notify-family POSTs."""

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


async def _notify_validation_handler(request: Request, exc: RequestValidationError):
    """Map body-validation failures on `POST /notify` back to the pre-M49.1
    `{ok, error, hint}` shape."""
    from fastapi.exception_handlers import request_validation_exception_handler
    if request.url.path != "/notify":
        return await request_validation_exception_handler(request, exc)
    return JSONResponse(
        {"ok": False,
         "error": f"bad payload: {exc.errors()}",
         "hint": "Expected {message: str, title?: str, urgency?: low|medium|high|critical}"},
        status_code=400,
    )


def install_middlewares(app: FastAPI, *, form_exempt_paths: Iterable[str]) -> list[str]:
    """Attach CORS, content-type enforcement, cookie auth, rate-limit, and validation handler."""
    cors_origins = _cors_origins_from_env()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Reachy-Token"],
    )
    if cors_origins:
        log.info("CORS: whitelisting origins=%s", cors_origins)
    else:
        log.info(
            "CORS: no origins whitelisted (REACHY_CORS_ORIGINS empty); "
            "all cross-origin requests will be blocked by the browser"
        )
    app.add_middleware(JSONContentTypeMiddleware, form_exempt_paths=form_exempt_paths)
    _auth.install_log_redaction()
    app.middleware("http")(_token_cookie_middleware)
    app.add_middleware(NotifyRateLimitMiddleware)
    app.exception_handler(RequestValidationError)(_notify_validation_handler)
    return cors_origins

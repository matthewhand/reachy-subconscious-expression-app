"""Run the webui:  python -m reachy_subconscious_expression_app.webui [--port 8082]."""

from __future__ import annotations

import argparse
import os
import sys
import threading

import uvicorn

from .auth import (
    InsecureStartupError,
    MODE_ENV,
    TOKEN_ENV,
    _current_mode,
    assert_safe_startup,
)
from .tls import TLS_PORT_ENV, resolve_bind, tls_port


def main() -> int:
    # Apply the same UNIT_ENV_DEFAULTS as the guardian so the webui reads
    # the correct effective configuration (e.g. EXPRESS_LLM_MODE=instructor)
    # even when those vars aren't explicitly set in ~/reachy-boot/.env.
    from reachy_subconscious_expression_app.main import _overlay_unit_env
    _overlay_unit_env()

    p = argparse.ArgumentParser()
    p.add_argument("--host", default=os.environ.get("WEBUI_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("WEBUI_PORT", "8082")))
    p.add_argument(
        "--tls-port",
        type=int,
        default=None,
        help=f"HTTPS port (default {TLS_PORT_ENV} or 8083; 0 disables)",
    )
    p.add_argument("--reload", action="store_true")
    p.add_argument(
        "--demo",
        action="store_true",
        help="Mocked robot (no guardian/motors). For hosted demos. Sets REACHY_DEMO=1.",
    )
    args = p.parse_args()
    if args.demo:
        from .demo import apply_env
        apply_env()
    if args.tls_port is not None:
        os.environ[TLS_PORT_ENV] = str(args.tls_port)

    # M49.10 — refuse to start if the bind interface is LAN-exposed AND
    # no token is configured AND we're in enforce mode. Print a loud
    # message + exit BEFORE uvicorn opens the socket so an operator who
    # accidentally runs `python -m reachy_subconscious_expression_app.webui`
    # on a fresh box doesn't briefly expose an unauthed surface to the LAN.
    try:
        assert_safe_startup(args.host)
    except InsecureStartupError as e:
        print("=" * 70, file=sys.stderr)
        print("INSECURE STARTUP REFUSED — Reachy WebUI auth guard", file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        print(str(e), file=sys.stderr)
        print("", file=sys.stderr)
        print(f"  Fix: export {TOKEN_ENV}=<your-shared-secret>", file=sys.stderr)
        print(f"  Or:  --host 127.0.0.1 (loopback-only)", file=sys.stderr)
        print(f"  Or:  {MODE_ENV}=warn  (log-but-allow; for migration only)",
              file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        return 2

    # Always log the resolved mode so the operator can see in journalctl
    # whether they're in enforce / warn / off without a separate `/auth`
    # introspection endpoint (which would itself need auth and is overkill).
    print(f"[auth] mode={_current_mode()} host={args.host} "
          f"token_configured={bool(os.environ.get(TOKEN_ENV))}",
          file=sys.stderr)

    app_import = "reachy_subconscious_expression_app.webui.server:app"
    tls = None if args.reload else resolve_bind()
    if args.reload and tls_port() != 0:
        print("[tls] --reload skips HTTPS (use without --reload for dual HTTP+HTTPS)",
              file=sys.stderr)

    if tls is not None:
        print(
            f"[tls] HTTPS on {args.host}:{tls.port}  cert={tls.certfile}",
            file=sys.stderr,
        )
        https_cfg = uvicorn.Config(
            app_import,
            host=args.host,
            port=tls.port,
            ssl_certfile=str(tls.certfile),
            ssl_keyfile=str(tls.keyfile),
            log_level="info",
        )
        https_server = uvicorn.Server(https_cfg)
        threading.Thread(
            target=https_server.run, name="webui-https", daemon=True,
        ).start()

    print(f"[http] HTTP on {args.host}:{args.port}", file=sys.stderr)
    uvicorn.run(
        app_import,
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

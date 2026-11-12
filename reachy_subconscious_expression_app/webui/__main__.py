"""Run the webui:  python -m reachy_subconscious_expression_app.webui [--port 8082]."""

from __future__ import annotations

import argparse
import os
import sys

import uvicorn


def main() -> int:
    from .demo import enabled as demo_enabled

    p = argparse.ArgumentParser()
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--reload", action="store_true")
    p.add_argument("--demo", action="store_true", help="Serve a hardware-free WebUI preview")
    args = p.parse_args()
    if args.demo or demo_enabled():
        uvicorn.run(
            "reachy_subconscious_expression_app.webui.demo:create_app",
            factory=True, host=args.host if args.host is not None else "127.0.0.1",
            port=args.port if args.port is not None else 8082,
            reload=args.reload, workers=1, log_level="info",
        )
        return 0

    from .auth import (
        InsecureStartupError, MODE_ENV, TOKEN_ENV, _current_mode, assert_safe_startup,
    )
    from reachy_subconscious_expression_app.main import _overlay_unit_env

    # Use the guardian's effective unit defaults for the live WebUI.
    _overlay_unit_env()
    if args.host is None:
        args.host = os.environ.get("WEBUI_HOST", "0.0.0.0")
    if args.port is None:
        args.port = int(os.environ.get("WEBUI_PORT", "8082"))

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

    uvicorn.run(
        "reachy_subconscious_expression_app.webui.server:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

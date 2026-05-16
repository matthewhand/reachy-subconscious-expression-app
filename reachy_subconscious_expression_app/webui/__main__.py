"""Run the webui:  python -m reachy_subconscious_expression_app.webui [--port 8082]."""

from __future__ import annotations

import argparse
import os
import sys

import uvicorn


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default=os.environ.get("WEBUI_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("WEBUI_PORT", "8082")))
    p.add_argument("--reload", action="store_true")
    args = p.parse_args()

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

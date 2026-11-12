#!/usr/bin/env python3
"""Loopback Pipecat webrtc runner (GET /status, POST /start, /api/offer).

Bind to 127.0.0.1 only. No robot motors, no room mic, no camera.
Requires the optional ``[webrtc]`` extra (aiortc) for SDP answers.

    python scripts/pipecat_mock_server.py --port 18186
"""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (loopback)")
    parser.add_argument("--port", type=int, default=18186)
    args = parser.parse_args(argv)
    try:
        import uvicorn
    except ImportError:
        print("uvicorn is required to run the mock", file=sys.stderr)
        return 2
    from reachy_subconscious_expression_app.conversation.pipecat_mock import create_app

    uvicorn.run(create_app(), host=args.host, port=int(args.port), log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

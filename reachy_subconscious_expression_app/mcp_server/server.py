"""MCP stdio server — minimal first cut.

Exposes:
  - tool   `get_state()` → returns the current robot state + last desire
  - tool   `enqueue_intent(intent, prosody?, intensity?)` → like desire_intent
  - resource `reachy://state` → same state info as a JSON resource
  - resource `reachy://capabilities` → static list of intents/prosodies/etc.

Run:  python -m reachy_subconscious_expression_app.mcp_server
This binds to stdio for use with Claude Desktop or `mcp` CLI.

Built on `mcp-1.27.0` (already installed in apps_venv). Greenfield — no
existing MCP code in the reference repos to borrow from.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from ..core.queue import DesiresQueue
from ..core.schema import MotionDesire

log = logging.getLogger("mcp-server")

# State file is updated by the WebUI's sources too; if the guardian is
# running in the same install, we can read its live state file as well.
STATE_FILE = Path("/tmp/reachy-state.json")
MARKER_FILE = Path("/tmp/announce/last.ts")


mcp = FastMCP("reachy-subconscious-expression")


@mcp.tool()
def get_state() -> dict:
    """Return current robot state, last announce, and current backend."""
    state = "UNKNOWN"
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text()).get("state", state)
        except Exception:
            pass

    last_announce = None
    if MARKER_FILE.exists():
        try:
            text = MARKER_FILE.read_text().strip().splitlines()
            if len(text) >= 2:
                last_announce = {"timestamp": float(text[0]), "message": text[1]}
        except Exception:
            pass

    return {
        "state": state,
        "backend": os.environ.get("BACKEND_PROVIDER", "huggingface"),
        "last_announce": last_announce,
        "ts": time.time(),
    }


@mcp.tool()
def enqueue_intent(intent: str, prosody: str = "calm", intensity: float = 0.5) -> dict:
    """Enqueue a motion desire on the robot. Fire-and-forget.

    Same fire-and-forget contract as the conscious-thread desire_intent tool.
    Use this from an external agent (Claude Desktop, etc.) to drive motion.
    """
    queue = DesiresQueue()
    try:
        desire = MotionDesire(
            source="tool_call", intent=intent, prosody=prosody, intensity=intensity,
        )
    except Exception as e:
        return {"queued": False, "error": str(e)}
    return queue.enqueue(desire)


@mcp.resource("reachy://state")
def state_resource() -> str:
    """Robot state snapshot as a JSON resource."""
    return json.dumps(get_state(), indent=2)


@mcp.resource("reachy://capabilities")
def capabilities_resource() -> str:
    """Static capabilities advertisement. M13 grows this for HA tools."""
    return json.dumps({
        "version": "0.0.1",
        "name": "reachy-subconscious-expression",
        "tools": ["get_state", "enqueue_intent"],
        "supported_intents": [
            "acknowledge", "answer", "greet", "decline", "clarify",
            "alert", "amused", "curious", "calm",
        ],
        "supported_prosodies": ["calm", "energetic", "terse", "warm", "serious"],
    }, indent=2)


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

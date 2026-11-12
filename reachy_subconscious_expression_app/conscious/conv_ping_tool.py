"""Proof tool: desk_ping is advertised to the HF realtime session.

Harmless: writes /tmp/reachy-desk-ping.json and returns pong.
Installed for the duration of a folded conv session, same seam as go_to_sleep.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict

log = logging.getLogger("conscious.conv_ping")

PING_TOOL_NAME = "desk_ping"
PING_PATH = Path("/tmp/reachy-desk-ping.json")

_DESCRIPTION = (
    "Proof-of-life tool. Call this when the user says ping, desk ping, "
    "or asks you to prove tools work. Writes a timestamped pong file on the robot "
    "and returns ok. No motors, no speech side effects."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "note": {
            "type": "string",
            "description": "Optional short note to store with the pong.",
        }
    },
    "required": [],
}


class DeskPingTool:
    name = PING_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def spec(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        note = str(kwargs.get("note") or "")
        payload = {
            "pong": True,
            "ts": time.time(),
            "note": note,
        }
        try:
            PING_PATH.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            log.exception("desk_ping: write failed")
            return {"status": "error", "detail": "could not write pong file"}
        log.info("desk_ping: wrote %s note=%r", PING_PATH, note)
        return {"status": "ok", "pong": True, "path": str(PING_PATH), "note": note}


def install_ping_tool(tool: DeskPingTool | None = None):
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — ping-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or DeskPingTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, PING_TOOL_NAME: tool}
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != PING_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv desk_ping tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("ping-tool install failed (non-fatal)")
        return None


def remove_ping_tool(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv desk_ping tool")
    except Exception:
        log.debug("ping-tool remove failed (non-fatal)", exc_info=True)

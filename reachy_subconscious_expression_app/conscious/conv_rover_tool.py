"""Install the rover tools into the conv tool registry for one session (issue #268).

Same seam as the camera, sleep and settings tools: add the tools to conv's two
registry globals when a session starts and restore them when it ends. Removal
always stops the wheels, disarms the motion gate and releases the serial port,
even if the registry restore itself fails.
"""

from __future__ import annotations

import logging
from typing import Optional

from ..rover.tools import RoverToolbox, rover_tools_disabled

log = logging.getLogger("conscious.conv_rover")


def install_rover_tools(toolbox: Optional[RoverToolbox] = None):
    """Register the rover tools. Returns a restore token, or None if skipped.

    Skipped when ``REACHY_ROVER_DISABLE=1`` or the conv tool module is missing.
    Creating the toolbox opens nothing; the serial port is first touched by a
    tool call.
    """
    if rover_tools_disabled():
        log.info("rover tools disabled by REACHY_ROVER_DISABLE")
        return None
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable: rover-tool install skipped", exc_info=True)
        return None
    box = None
    try:
        box = toolbox or RoverToolbox()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, **box.tools}
        names = set(box.tools)
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") not in names]
        specs.extend(t.spec() for t in box.tools.values())
        core.ALL_TOOL_SPECS = specs
        log.info("installed rover tools: %s", sorted(names))
        return (saved_tools, saved_specs, box)
    except Exception:
        log.exception("rover-tool install failed (non-fatal)")
        if box is not None:
            box.shutdown()
        return None


def remove_rover_tools(token) -> None:
    """Stop and disarm first, then restore the registry. Safe with None."""
    if token is None:
        return
    saved_tools, saved_specs, box = token
    try:
        box.shutdown()
    finally:
        try:
            import reachy_mini_conversation_app.tools.core_tools as core
            core.ALL_TOOLS = saved_tools
            core.ALL_TOOL_SPECS = saved_specs
            log.info("removed rover tools")
        except Exception:
            log.debug("rover-tool registry restore failed (non-fatal)", exc_info=True)

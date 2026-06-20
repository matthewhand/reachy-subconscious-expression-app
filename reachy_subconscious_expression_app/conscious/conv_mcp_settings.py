"""M97 — persistent master toggle for MCP-bridge tools in the live conversation.

M97 surfaces the ENABLED MCP bridges (Home Assistant and friends) to the live
realtime conversation model, so the voice can actuate the home — read state
*and* call services (lights / climate / locks). The user has explicitly signed
off on real write actuation by the voice model.

This module is ONLY the on/off switch: a persistent, **default-ON** bool,
following the same file-backed pattern as :mod:`..webui.hud` (the M92 2D-HUD
toggle — closest registry-bool precedent, default likewise inverted). A missing
or unreadable file means **on**, so the feature ships live out of the box; an
operator's explicit "off" survives a reboot.

Two things gate on this:
  * :func:`..conscious.conv_mcp_tools.install_mcp_tools` is a no-op when this
    returns ``False`` — no bridges opened, no subprocesses spawned, no tools
    advertised. That is the kill-switch: flip it off and the conv loop never
    touches MCP at all.
  * ``webui/settings_registry.py`` exposes it as the "MCP tools in conversation"
    entry on the Settings page (generic registry UI + ``/config`` API for free).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("conscious.conv_mcp_settings")

# Persistent: the operator's choice survives a reboot. File contents:
# "on" | "off" (missing == on / default).
MCP_IN_CONV_FILE: Path = persistent_path(
    "REACHY_MCP_IN_CONVERSATION_FILE", "mcp-in-conversation"
)


def enabled() -> bool:
    """Whether enabled MCP bridges are surfaced to the live conversation.

    Default-ON: a missing/unreadable file means ON — the feature ships live
    and the operator opts out from the Settings page. Any value other than an
    explicit off-token counts as on (same idiom as :func:`..webui.hud.enabled`).
    """
    try:
        raw = MCP_IN_CONV_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:
        log.debug("mcp_in_conversation enabled() read failed", exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")  # anything else -> on


def set_enabled(value: bool) -> None:
    """Persist the toggle. Atomic write (tmp + os.replace) — same pattern as
    :func:`..webui.hud.set_enabled` / ``antenna.set_enabled``."""
    v = "on" if value else "off"
    MCP_IN_CONV_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MCP_IN_CONV_FILE.with_suffix(MCP_IN_CONV_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, MCP_IN_CONV_FILE)

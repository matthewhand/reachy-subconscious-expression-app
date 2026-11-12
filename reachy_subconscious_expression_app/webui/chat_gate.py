"""Host-only conversation gate — whether Active may start chat.

The WebUI sidecar owns this file. The navbar Chat control reads and writes
it. Off does not wake the robot: it only refuses new conversation on /wake
and hangs up any live session via terminate_conv. Missing file == ON.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("chat_gate")

CHAT_FILE: Path = persistent_path("REACHY_CHAT_ENABLED_FILE", "chat-enabled")


def enabled() -> bool:
    """Whether conversation may start. Default ON if the file is missing."""
    try:
        raw = CHAT_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:  # noqa: BLE001
        log.debug("chat_gate enabled() read failed; defaulting on", exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")


def set_enabled(value: bool) -> None:
    """Persist the chat gate. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    CHAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CHAT_FILE.with_suffix(CHAT_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, CHAT_FILE)
    log.info("chat_gate set to %s", v)

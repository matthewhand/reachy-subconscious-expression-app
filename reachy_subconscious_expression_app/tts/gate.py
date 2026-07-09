"""Master TTS on/off gate — DEFAULT OFF (WIP).

The subconscious announcement TTS stack (piper / supertonic / espeak / network)
does **not** share a voice with the conversation agent (Hugging Face / realtime
session voice). Until those are unified, spoken announcements sound like a
different character than the chat agent — bad UX.

This module is the single kill-switch for **all** subconscious TTS:

* :func:`speak` (engines, boot announce, service rest line, voice preview)
* motion-executor announce paths (notifications, guard enter/exit, etc.)

Conversation-agent speech (the realtime backend's own audio) is **not** gated
here — only the separate TTS announcement layer.

DEFAULT OFF: a missing / unreadable config file means silent. Operators turn
it on from Settings when deliberately testing the WIP Voice tab. The sink
re-reads live per utterance so a flip takes effect on the next speak, no
restart.

Env override of the file path: ``REACHY_TTS_ENABLED_FILE``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("tts.gate")

# DEFAULT OFF — WIP: voices don't match the conversation agent yet.
DEFAULT_ENABLED = False

# Persistent. File contents: "on" | "off". MISSING == off (WIP default).
ENABLED_FILE: Path = persistent_path("REACHY_TTS_ENABLED_FILE", "tts-enabled")


def enabled() -> bool:
    """Whether subconscious TTS may speak. Default OFF (missing file = off)."""
    try:
        raw = ENABLED_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return DEFAULT_ENABLED
    except Exception:  # noqa: BLE001 — never let a bad file re-enable speech
        log.debug("tts enabled() read failed; defaulting off", exc_info=True)
        return DEFAULT_ENABLED
    if raw in ("on", "1", "true", "yes"):
        return True
    if raw in ("off", "0", "false", "no", ""):
        return False
    # Unknown garbage → fail closed (silent), matching WIP default.
    return DEFAULT_ENABLED


def set_enabled(value: bool) -> None:
    """Persist the master TTS toggle. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    ENABLED_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ENABLED_FILE.with_suffix(ENABLED_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, ENABLED_FILE)
    log.info("tts master gate set to %s (WIP feature)", v)

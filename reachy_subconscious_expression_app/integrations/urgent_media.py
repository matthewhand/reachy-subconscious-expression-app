"""Pause a configured HA media_player during urgent announces, then resume.

Local default is the living-room Chromecast TV (``media_player.tv``). Override
with env ``REACHY_URGENT_MEDIA_PLAYER`` or the persistent file. No-ops when HA
is not configured or the entity is missing/idle. Never raises.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("urgent_media")

ENTITY_FILE: Path = persistent_path(
    "REACHY_URGENT_MEDIA_PLAYER_FILE", "urgent-media-player")
DEFAULT_ENTITY = "media_player.tv"


def entity_id() -> str | None:
    """Configured HA media_player entity, or None if disabled (empty)."""
    env = (os.environ.get("REACHY_URGENT_MEDIA_PLAYER") or "").strip()
    if env:
        return env
    try:
        raw = ENTITY_FILE.read_text().strip()
        if raw:
            return raw
    except FileNotFoundError:
        pass
    except Exception:
        log.debug("urgent_media entity read failed", exc_info=True)
    return DEFAULT_ENTITY or None


def set_entity_id(eid: str | None) -> None:
    v = (eid or "").strip()
    ENTITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ENTITY_FILE.with_suffix(ENTITY_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, ENTITY_FILE)
    log.info("urgent media_player set to %r", v or "(disabled)")


def pause_if_playing() -> bool:
    """Pause the target if HA reports ``playing``. True iff we paused it."""
    eid = entity_id()
    if not eid:
        return False
    try:
        from . import ha_client
        if not ha_client.ha_url() or not ha_client.ha_token():
            return False
        st = ha_client.ha_get(f"/api/states/{eid}")
        if not st.get("ok"):
            log.info("urgent media skip pause: %s", st.get("error"))
            return False
        data = st.get("data") if isinstance(st.get("data"), dict) else {}
        state = (data.get("state") or "").lower()
        if state != "playing":
            log.info("urgent media %s state=%s — not pausing", eid, state or "?")
            return False
        out = ha_client.call_service(
            "media_player", "media_pause", {"entity_id": eid})
        if not out.get("ok"):
            log.warning("urgent media pause failed: %s", out.get("error"))
            return False
        log.info("urgent media paused %s", eid)
        return True
    except Exception:
        log.debug("urgent media pause raised", exc_info=True)
        return False


def resume_if_paused(was_playing: bool) -> None:
    """Resume only if :func:`pause_if_playing` actually paused."""
    if not was_playing:
        return
    eid = entity_id()
    if not eid:
        return
    try:
        from . import ha_client
        out = ha_client.call_service(
            "media_player", "media_play", {"entity_id": eid})
        if out.get("ok"):
            log.info("urgent media resumed %s", eid)
        else:
            log.warning("urgent media resume failed: %s", out.get("error"))
    except Exception:
        log.debug("urgent media resume raised", exc_info=True)

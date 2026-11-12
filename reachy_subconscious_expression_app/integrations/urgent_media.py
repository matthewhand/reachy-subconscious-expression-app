"""Pause configured HA media_players during urgent announces, then resume.

Default is the living-room Chromecast TV (``media_player.tv``). Operators pick
one or more ``media_player.*`` entities in Settings → Integrations. Override
with env ``REACHY_URGENT_MEDIA_PLAYER`` (comma-separated). No-ops when HA is
not configured. Never raises.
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


def _parse_ids(raw: str) -> list[str]:
    out: list[str] = []
    for part in raw.replace(",", "\n").splitlines():
        eid = part.strip()
        if eid and eid not in out:
            out.append(eid)
    return out


def entity_ids() -> list[str]:
    """Configured HA media_player entity ids (may be empty)."""
    env = (os.environ.get("REACHY_URGENT_MEDIA_PLAYER") or "").strip()
    if env:
        return _parse_ids(env)
    try:
        raw = ENTITY_FILE.read_text()
        ids = _parse_ids(raw)
        if ids:
            return ids
        if raw.strip() == "":
            return []
    except FileNotFoundError:
        pass
    except Exception:
        log.debug("urgent_media entity read failed", exc_info=True)
    return [DEFAULT_ENTITY] if DEFAULT_ENTITY else []


def entity_id() -> str | None:
    """First configured entity, or None. Back-compat for single-target callers."""
    ids = entity_ids()
    return ids[0] if ids else None


def set_entity_ids(ids: list[str] | None) -> None:
    cleaned = _parse_ids("\n".join(ids or []))
    ENTITY_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ENTITY_FILE.with_suffix(ENTITY_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write("\n".join(cleaned))
        if cleaned:
            _f.write("\n")
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, ENTITY_FILE)
    log.info("urgent media_players set to %s", cleaned or "(none)")


def set_entity_id(eid: str | None) -> None:
    set_entity_ids([eid] if eid else [])


def list_ha_media_players() -> list[dict]:
    """HA media_player entities: ``{entity_id, name, state}``. Empty if HA down."""
    try:
        from . import ha_client
        if not ha_client.ha_url() or not ha_client.ha_token():
            return []
        st = ha_client.get_states()
        if not st.get("ok") or not isinstance(st.get("data"), list):
            return []
        rows = []
        for e in st["data"]:
            if not isinstance(e, dict):
                continue
            eid = e.get("entity_id") or ""
            if not eid.startswith("media_player."):
                continue
            attrs = e.get("attributes") or {}
            name = attrs.get("friendly_name") or eid
            rows.append({
                "entity_id": eid,
                "name": name,
                "state": e.get("state") or "unknown",
            })
        rows.sort(key=lambda r: (r["name"] or "").lower())
        return rows
    except Exception:
        log.debug("list_ha_media_players failed", exc_info=True)
        return []


def pause_if_playing() -> list[str]:
    """Pause every configured player that HA reports ``playing``.

    Returns the entity ids we actually paused (so resume only hits those).
    """
    paused: list[str] = []
    ids = entity_ids()
    if not ids:
        return paused
    try:
        from . import ha_client
        if not ha_client.ha_url() or not ha_client.ha_token():
            return paused
        for eid in ids:
            st = ha_client.ha_get(f"/api/states/{eid}")
            if not st.get("ok"):
                log.info("urgent media skip %s: %s", eid, st.get("error"))
                continue
            data = st.get("data") if isinstance(st.get("data"), dict) else {}
            state = (data.get("state") or "").lower()
            if state != "playing":
                log.info("urgent media %s state=%s — not pausing", eid, state or "?")
                continue
            out = ha_client.call_service(
                "media_player", "media_pause", {"entity_id": eid})
            if not out.get("ok"):
                log.warning("urgent media pause failed %s: %s", eid, out.get("error"))
                continue
            log.info("urgent media paused %s", eid)
            paused.append(eid)
    except Exception:
        log.debug("urgent media pause raised", exc_info=True)
    return paused


def resume_if_paused(paused: bool | list[str] | None) -> None:
    """Resume players we paused. ``True`` means all configured (legacy)."""
    if not paused:
        return
    if paused is True:
        ids = entity_ids()
    else:
        ids = list(paused)
    if not ids:
        return
    try:
        from . import ha_client
        for eid in ids:
            out = ha_client.call_service(
                "media_player", "media_play", {"entity_id": eid})
            if out.get("ok"):
                log.info("urgent media resumed %s", eid)
            else:
                log.warning("urgent media resume failed %s: %s", eid, out.get("error"))
    except Exception:
        log.debug("urgent media resume raised", exc_info=True)

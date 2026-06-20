"""M94 — persistent toggles for the top-bar camera-capture thumbnail.

The WebUI top bar (``templates/base.html``, every page) can show the most
recent guard-camera capture as a small click-through thumbnail next to the
noise ticker. This module is ONLY the switches: two persistent, default-ON
bools, following the same file-backed pattern as :mod:`.hud` (the M92
registry-bool precedent) — a missing or unreadable file means **on**, so the
thumbnail ships visible and an operator's explicit "off" survives a reboot.

  * ``enabled()`` — show the thumbnail at all. While off, base.html emits no
    thumbnail markup and no polling script (zero network cost).
  * ``prefer_cv()`` — prefer the most recent capture that carries an M86
    CV detection (tiered Haar→YOLO) over the plain newest-by-time frame,
    falling back to newest when no detection-bearing capture exists. Only
    meaningful while ``enabled()`` is on (the Settings UI greys it out).

Consumed in three places:
  * ``webui/settings_registry.py`` — the "Top-bar capture thumbnail" entry
    on the Settings page (generic registry UI + ``/config/topbar_thumb``
    API, for free).
  * ``webui/server.py`` ``_render`` — every page render passes both flags
    so base.html only emits the thumbnail markup while the toggle is on.
  * ``webui/routers/guard_gallery.py`` — the read-only
    ``/guard/latest_capture`` route the thumbnail polls (the route itself
    is toggle-independent; the *page* decides whether to poll).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("topbar_thumb")

# Persistent: the operator's choice survives a reboot. File contents:
# "on" | "off" (missing == on / default). One file per bool so each can be
# flipped independently and tests can redirect them separately.
THUMB_FILE: Path = persistent_path("REACHY_TOPBAR_THUMB_FILE", "topbar-thumb")
PREFER_CV_FILE: Path = persistent_path(
    "REACHY_TOPBAR_THUMB_PREFER_CV_FILE", "topbar-thumb-prefer-cv")


def _read_flag(path: Path) -> bool:
    """Default-ON file-backed bool: missing/unreadable/junk all mean ON —
    only an explicit negative ("off"/"0"/"false"/"no") turns it off."""
    try:
        raw = path.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:
        log.debug("topbar_thumb: read %s failed", path, exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")


def _write_flag(path: Path, value: bool) -> None:
    """Atomic write (tmp + os.replace) — same pattern as ``hud.set_enabled``."""
    v = "on" if value else "off"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, path)


def enabled() -> bool:
    """Whether the top-bar thumbnail renders at all. Default-ON."""
    return _read_flag(THUMB_FILE)


def set_enabled(value: bool) -> None:
    """Persist the show-thumbnail toggle."""
    _write_flag(THUMB_FILE, value)


def prefer_cv() -> bool:
    """Whether the thumbnail prefers the newest DETECTION-bearing capture
    over the plain newest frame. Default-ON."""
    return _read_flag(PREFER_CV_FILE)


def set_prefer_cv(value: bool) -> None:
    """Persist the prefer-CV-detection toggle."""
    _write_flag(PREFER_CV_FILE, value)

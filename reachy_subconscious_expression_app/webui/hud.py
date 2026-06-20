"""M92 — persistent toggle for the 2D HUD widget on the Signals tab.

The HUD is a hand-authored SVG schematic of the robot (head, antennas,
Stewart-platform neck, body-yaw base, camera, mic, speaker) with callout
boxes that light up while their part is engaged and fade out afterwards
(see ``templates/signals.html`` + ``static/hud_2d.js``).

This module is ONLY the on/off switch: a persistent, default-ON bool,
following the same file-backed pattern as :mod:`..antenna` (the closest
registry-bool precedent) but with the default inverted — a missing or
unreadable file means **on**, so the HUD shows up out of the box and an
operator's explicit "off" survives a reboot.

Consumed in two places:
  * ``webui/settings_registry.py`` — the "2D HUD" entry on the Settings
    page (generic registry UI + ``/config/hud_2d`` API, for free).
  * ``webui/routers/config_tabs.py`` — the ``/signals`` page handler
    passes ``hud_2d=enabled()`` so the template only renders the HUD
    markup while the toggle is on.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("hud")

# Persistent: the operator's choice survives a reboot. File contents:
# "on" | "off" (missing == on / default).
HUD_2D_FILE: Path = persistent_path("REACHY_HUD_2D_FILE", "hud-2d")


def enabled() -> bool:
    """Whether the 2D HUD renders on the Signals tab. Default-ON: a
    missing/unreadable file means ON — the HUD ships visible and the
    operator opts out from the Settings page."""
    try:
        raw = HUD_2D_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:
        log.debug("hud enabled() read failed", exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")  # anything else -> on


def set_enabled(value: bool) -> None:
    """Persist the toggle. Atomic write (tmp + os.replace) — same pattern
    as ``antenna.set_enabled``."""
    v = "on" if value else "off"
    HUD_2D_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = HUD_2D_FILE.with_suffix(HUD_2D_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, HUD_2D_FILE)

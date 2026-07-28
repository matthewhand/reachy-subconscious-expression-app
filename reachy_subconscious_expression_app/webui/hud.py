"""M92 — persistent toggle for the 2D HUD schematic (currently unwired).

The HUD *was* a hand-authored SVG schematic of the robot (head, antennas,
Stewart-platform neck, body-yaw base, camera, mic, speaker) with callout
boxes. Assets may still exist under ``templates/_hud2d_svg.html`` /
``static/hud_2d.js``, but the slim Signals page **does not render** them.

This module is ONLY the on/off switch: a persistent, default-ON bool
(file-backed; missing file means ON). Settings → Display exposes the
toggle via the settings registry so the preference survives reboots, but
flipping it has **no live UI effect** until a future layout re-attaches
the widget (or the toggle is removed).

Consumed today:
  * ``webui/settings_registry.py`` — "2D HUD" Settings → Display card +
    ``/config/hud_2d`` API.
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
    """Stored preference for the 2D HUD (default ON if file missing).

    Note: Signals no longer mounts the HUD; this flag is reserved for a
    future re-attach (or for operators who already flipped it off)."""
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

"""Persistent toggle: boot capability announcement.

Default OFF — the robot stays quiet on restart. The operator opts in via
the WebUI Settings → Behaviour section.
"""

from __future__ import annotations

import logging
import os

from ..core.state_paths import persistent_path

log = logging.getLogger("guardian")

BOOT_ANNOUNCE_FILE = persistent_path(
    "REACHY_BOOT_ANNOUNCE_FILE", "boot-announce"
)

DEFAULT_BOOT_ANNOUNCE_ON = False


def active() -> bool:
    """True if the boot capability announcement is enabled (default OFF)."""
    p = BOOT_ANNOUNCE_FILE
    if not p.exists():
        return DEFAULT_BOOT_ANNOUNCE_ON
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_BOOT_ANNOUNCE_ON
    if raw == "1":
        return True
    if raw == "0":
        return False
    return DEFAULT_BOOT_ANNOUNCE_ON


def set_active(value: bool) -> None:
    """Write "1" or "0" into the toggle file (creating parents)."""
    p = BOOT_ANNOUNCE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("1" if value else "0")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(p)
    log.info("boot-announce set to %s", "on" if value else "off")


def clear() -> bool:
    """Remove the toggle file, reverting to the default (OFF). Returns True if removed."""
    p = BOOT_ANNOUNCE_FILE
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False

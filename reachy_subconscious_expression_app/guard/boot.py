"""Guard-on-boot flag — auto-enter guard mode after startup.

When set, the guardian enters guard mode shortly after it powers on (once the
subconscious has energized the motors), so the robot resumes guarding after a
reboot — a sentry that survives a power-cycle while the operator is away.
Default OFF. Persistent (a tiny on/off file in the state dir).

The guardian reads :func:`enabled` at startup; the WebUI settings registry
wraps :func:`enabled`/:func:`set_enabled` so it appears as a Settings toggle.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("guard.boot")

GUARD_ON_BOOT_FILE: Path = persistent_path("REACHY_GUARD_ON_BOOT_FILE", "guard-on-boot")


def enabled() -> bool:
    """Whether the robot should auto-enter guard mode on boot. Default OFF —
    a missing/malformed file means off."""
    try:
        return GUARD_ON_BOOT_FILE.read_text().strip().lower() in ("on", "1", "true", "yes")
    except (FileNotFoundError, OSError):
        return False
    except Exception:  # noqa: BLE001
        log.debug("guard-on-boot read failed", exc_info=True)
        return False


def set_enabled(value: bool) -> None:
    """Persist the guard-on-boot flag (atomic on/off write)."""
    v = "on" if value else "off"
    try:
        GUARD_ON_BOOT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = GUARD_ON_BOOT_FILE.with_suffix(GUARD_ON_BOOT_FILE.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(v)
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, GUARD_ON_BOOT_FILE)
        log.info("guard-on-boot set to %s", v)
    except OSError:
        log.warning("guard-on-boot write to %s failed", GUARD_ON_BOOT_FILE, exc_info=True)

"""On-boot mode — what the robot does after it powers on.

Five modes (persisted as a tiny single-word file in the state dir):

  * ``statue`` — energised and standing still, NO auto-chat on boot: the
    guardian waits in Statue with the camera wave detector running and the
    wake-word armed; a wave or a wake-word greets and starts chat, and when the
    chat ends it returns to Statue (issue #48). The default.
  * ``awake`` — energised + idle and a conversation auto-started on boot (the
    pre-#48 behaviour).
  * ``guard`` — once the subconscious has energised the motors, enter guard
    mode (the watchful patrol). A sentry that survives a power-cycle while the
    operator is away. This is the old "guard-on-boot ON" behaviour.
  * ``sleep`` — once the subconscious is up, go straight to sleep (motors rest,
    mic still armed for a wake-word). The robot powers on quietly and waits.
  * ``disabled`` — fully passive: turn the wake-word mic OFF (the persistent
    'listening' master switch) and go to sleep. The robot powers on silent and
    deaf — it won't respond to a wake-word at all. Only the dashboard
    (Wake / the Listening toggle) can bring it back.

Default ``statue`` (a missing/malformed file) — a fresh boot stands still and
waits to be waved at or called by name, rather than talking at the room
(issue #48 amendment; previously ``disabled``). The guardian reads :func:`mode` at startup. The WebUI
exposes it as the "On boot" select (``GET``/``POST /boot_mode``).

Back-compat: this used to be a boolean ``guard-on-boot`` on/off file consumed
via :func:`enabled`/:func:`set_enabled`. Those wrappers are kept (the Guard
tab toggle, the continuous-patrol cadence, and the legacy ``guard_on_boot``
registry setting still use them) and now map onto the tri-state: ``enabled()``
is ``mode() == "guard"``; ``set_enabled(True/False)`` writes ``guard``/``awake``.
Legacy ``on``/``off`` files are read transparently (``on`` → guard, else awake).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("guard.boot")

# Filename kept as "guard-on-boot" (and the same env override) so existing
# installs' persisted value is read in place — no migration step needed.
GUARD_ON_BOOT_FILE: Path = persistent_path("REACHY_GUARD_ON_BOOT_FILE", "guard-on-boot")

# Order = the dashboard dropdown order (most-passive → most-active).
VALID_MODES: tuple[str, ...] = ("disabled", "sleep", "statue", "awake", "guard")
# Default when no boot mode has been chosen (missing/garbage file): Statue —
# motors up but still, no chat until someone waves or says a wake-word, so the
# robot never starts talking at the room on its own (issue #48).
DEFAULT_MODE = "statue"

# Legacy boolean truthy tokens that mean "guard on boot" (pre-tri-state files).
_LEGACY_GUARD_TOKENS = frozenset({"on", "1", "true", "yes"})


def mode() -> str:
    """The on-boot mode: ``"disabled"`` | ``"sleep"`` | ``"statue"`` |
    ``"awake"`` | ``"guard"``.

    Default ``"statue"`` for a missing/malformed file (stands still, waits for
    a wave or wake-word). Every explicit token is handled so it always round-trips; legacy
    on/off files migrate transparently: ``on``/``1``/``true``/``yes`` →
    ``guard``, ``off`` → ``awake`` (the old "boot normally")."""
    try:
        raw = GUARD_ON_BOOT_FILE.read_text().strip().lower()
    except (FileNotFoundError, OSError):
        return DEFAULT_MODE
    except Exception:  # noqa: BLE001
        log.debug("boot-mode read failed", exc_info=True)
        return DEFAULT_MODE
    if raw == "disabled":
        return "disabled"
    if raw == "guard" or raw in _LEGACY_GUARD_TOKENS:
        return "guard"
    if raw == "sleep":
        return "sleep"
    if raw == "statue":
        return "statue"
    if raw in ("awake", "off"):  # explicit awake, or legacy 'off' = boot normally
        return "awake"
    return DEFAULT_MODE  # missing handled above; anything unrecognised → default


def set_mode(value: str) -> None:
    """Persist the on-boot mode (atomic write). Raises ``ValueError`` on a
    value outside :data:`VALID_MODES`."""
    v = (value or "").strip().lower()
    if v not in VALID_MODES:
        raise ValueError(
            f"boot mode must be one of {VALID_MODES}, got {value!r}")
    try:
        GUARD_ON_BOOT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = GUARD_ON_BOOT_FILE.with_suffix(GUARD_ON_BOOT_FILE.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(v)
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, GUARD_ON_BOOT_FILE)
        log.info("boot mode set to %s", v)
    except OSError:
        log.warning("boot-mode write to %s failed", GUARD_ON_BOOT_FILE, exc_info=True)


def enabled() -> bool:
    """Back-compat: True iff the on-boot mode is ``guard`` (the old
    guard-on-boot flag). Used by the Guard-tab toggle, the continuous-patrol
    cadence, and the legacy ``guard_on_boot`` registry setting."""
    return mode() == "guard"


def set_enabled(value: bool) -> None:
    """Back-compat setter: ``True`` → boot ``guard``; ``False`` → the default
    boot mode (``statue``).

    Issue #56 (C14): "off" used to write ``awake`` (auto-chat on boot), so
    toggling Guard-on-boot on and off again silently changed the boot mode
    away from the Statue default. Turning it off when guard is not the
    current boot mode leaves the chosen mode alone."""
    if value:
        set_mode("guard")
    elif mode() == "guard":
        set_mode(DEFAULT_MODE)

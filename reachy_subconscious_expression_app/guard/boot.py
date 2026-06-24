"""On-boot mode — what the robot does after it powers on.

Four modes (persisted as a tiny single-word file in the state dir):

  * ``awake`` — energised + idle + wake-word armed. The historical default;
    the guardian's StateMachine boots into IDLE and nothing extra happens.
  * ``guard`` — once the subconscious has energised the motors, enter guard
    mode (the watchful patrol). A sentry that survives a power-cycle while the
    operator is away. This is the old "guard-on-boot ON" behaviour.
  * ``sleep`` — once the subconscious is up, go straight to sleep (motors rest,
    mic still armed for a wake-word). The robot powers on quietly and waits.
  * ``disabled`` — fully passive: turn the wake-word mic OFF (the persistent
    'listening' master switch) and go to sleep. The robot powers on silent and
    deaf — it won't respond to a wake-word at all. Only the dashboard
    (Wake / the Listening toggle) can bring it back.

Default ``disabled`` (a missing/malformed file) — a fresh boot powers on silent
and deaf rather than surprising the room; the operator opts into a more-active
mode from the dashboard. The guardian reads :func:`mode` at startup. The WebUI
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
VALID_MODES: tuple[str, ...] = ("disabled", "sleep", "awake", "guard")
# Safe default when no boot mode has been chosen (missing/garbage file): power
# on silent + deaf so the robot never surprises the room on a fresh boot. An
# operator opts into a more-active mode explicitly from the dashboard.
DEFAULT_MODE = "disabled"

# Legacy boolean truthy tokens that mean "guard on boot" (pre-tri-state files).
_LEGACY_GUARD_TOKENS = frozenset({"on", "1", "true", "yes"})


def mode() -> str:
    """The on-boot mode: ``"disabled"`` | ``"sleep"`` | ``"awake"`` | ``"guard"``.

    Default ``"disabled"`` for a missing/malformed file (powers on silent +
    deaf). Every explicit token is handled so it always round-trips; legacy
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
    """Back-compat setter: ``True`` → boot ``guard``; ``False`` → boot
    ``awake`` (the historical "off" = a normal energised boot)."""
    set_mode("guard" if value else "awake")

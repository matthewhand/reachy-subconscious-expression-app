"""M51 — persistent state directory + one-shot /tmp → XDG migration.

Background: every file we wrote to ``/tmp/reachy-*`` lived on tmpfs on
Raspberry Pi OS (RAM-backed; confirmed ``tmpfs ... size=1943896k``) and
got wiped on every Pi reboot. 12 of those files actually carried state
worth surviving (notifications history, coalesce/snooze maps, quiet
window, TTS engine choice, etc.); the rest were ephemeral by design and
keep living in ``/tmp/``.

This module owns the new home — ``~/.local/state/reachy/`` (XDG state
dir, honoring ``XDG_STATE_HOME``) — and a one-shot helper that copies
any pre-existing ``/tmp/reachy-<name>`` legacy file to the new path on
first start. Idempotent: re-running with a populated XDG dir is a no-op.

Persistent constants STILL honor their per-file env var first, so tests
and advanced ops can keep redirecting individual files without touching
the rest. The lookup order on each persistent constant is:

  1. file-specific env var (e.g. ``REACHY_NOTIFICATIONS_PATH``)
  2. XDG state dir path returned by :func:`state_dir`
  3. (legacy) ``/tmp/reachy-<name>`` — only via auto-migrate copy

We deliberately leave the ``/tmp`` originals in place after migration
so a botched copy doesn't lose data — the user can ``rm`` them by hand
once they're satisfied the new path is in use.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger("state_paths")


def state_dir() -> Path:
    """XDG state dir for the reachy app.

    Honors ``XDG_STATE_HOME`` when set (per the XDG Base Directory spec),
    otherwise falls back to ``~/.local/state``. Always returns
    ``<base>/reachy`` and ensures the directory exists. Creation failures
    propagate so a bad permissions setup surfaces immediately rather
    than silently dropping state.
    """
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    p = Path(base) / "reachy"
    p.mkdir(parents=True, exist_ok=True)
    return p


# (legacy /tmp path, new XDG-relative basename). The list is the
# single source of truth for what counts as "persistent state worth
# migrating"; ephemeral files (motor heartbeat, joint positions,
# ambient-noise snapshot, locks, etc.) are deliberately excluded.
_MIGRATION_PAIRS: tuple[tuple[str, str], ...] = (
    # notifications.py
    ("/tmp/reachy-notifications.jsonl", "notifications.jsonl"),
    ("/tmp/reachy-pending-notifications.jsonl", "pending-notifications.jsonl"),
    ("/tmp/reachy-coalesce-state.json", "coalesce-state.json"),
    ("/tmp/reachy-notify-snooze.json", "notify-snooze.json"),
    ("/tmp/reachy-quiet-until", "quiet-until"),
    ("/tmp/reachy-batch-summary-llm", "batch-summary-llm"),
    ("/tmp/reachy-intro-pool-mode", "intro-pool-mode"),
    ("/tmp/reachy-interpret-mode", "interpret-mode"),
    # auto_quiet.py
    ("/tmp/reachy-quiet-source.json", "quiet-source.json"),
    ("/tmp/reachy-auto-quiet-history.jsonl", "auto-quiet-history.jsonl"),
    # tts/engines.py
    ("/tmp/reachy-tts-engine.txt", "tts-engine.txt"),
    # agents/completion_handler.py (M34)
    ("/tmp/reachy-conv-inject.jsonl", "conv-inject.jsonl"),
    # bin/milestone_announce.py
    ("/tmp/reachy-notify-silence-until", "notify-silence-until"),
)


def auto_migrate_from_tmp() -> int:
    """One-shot: copy any pre-existing ``/tmp/reachy-<name>`` legacy file
    that has no XDG-state counterpart yet, so a Pi reboot doesn't wipe
    operator state on the cutover.

    Idempotent: if the new path already exists we leave it alone, even
    if the /tmp twin has fresher mtime — the new path wins by design.
    Leaves the /tmp original as a backup; the user removes it manually
    after confirming everything works.

    Returns the number of files actually copied.
    """
    target_dir = state_dir()
    copied = 0
    for src, basename in _MIGRATION_PAIRS:
        dst = target_dir / basename
        if dst.exists():
            continue
        src_p = Path(src)
        if not src_p.exists():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_p, dst)
            copied += 1
            log.info("M51 auto-migrate: copied %s -> %s", src, dst)
        except Exception:
            log.exception("M51 auto-migrate failed for %s -> %s", src, dst)
    return copied


def persistent_path(env_var: str, basename: str) -> Path:
    """Resolve a persistent state file path with the standard precedence:

    1. ``env_var`` value (full path, takes precedence — preserves test
       isolation AND lets advanced users keep the old behaviour).
    2. ``state_dir() / basename`` otherwise.

    Used by the per-module constants so they share one implementation.
    """
    override = os.environ.get(env_var)
    if override:
        return Path(override)
    return state_dir() / basename


# ---- M50.5 — persistent ambient-noise history ---------------------------

# The point-in-time ambient-noise snapshot stays ephemeral on /tmp (it is
# rewritten every ~5s and has no value across reboots) — see M51's
# _MIGRATION_PAIRS comment for the exclusion. But the *time-series* of
# RMS samples IS worth keeping across reboots: M50.5's Signals-tab chart
# needs to render the last 1h–5h of room loudness, and the publisher
# itself only writes the snapshot. So we add a sibling JSONL whose path
# lives here, in lockstep with the rest of the persistent state.
#
# Default lives next to the other XDG state files. Env-overridable for
# tests (the publisher and the /ambient_noise/history endpoint both
# resolve through this constant so they cannot drift).
def ambient_noise_history_path() -> Path:
    """Resolve the M50.5 history-JSONL path. Env-overridable via
    ``REACHY_AMBIENT_NOISE_HISTORY_FILE`` (test isolation + advanced ops).

    Returns a function rather than a module-level Path so test
    monkeypatching of ``XDG_STATE_HOME`` mid-process still takes effect —
    same shape as :func:`state_paths.state_dir`.
    """
    return persistent_path(
        "REACHY_AMBIENT_NOISE_HISTORY_FILE", "ambient-noise-history.jsonl",
    )

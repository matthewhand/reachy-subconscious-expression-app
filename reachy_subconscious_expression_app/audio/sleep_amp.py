"""Speaker-amp control while asleep (sleep lock, docs/SLEEP_LOCK.md).

The card exposes two playback controls: ``PCM`` (index 0 — the level the
sleep fade / chat / night-volume move) and ``PCM,1`` (the speaker amp stage).
``PCM,1`` was found at 100% while the robot slept — a likely hiss/whine
source even with ``PCM`` faded to 0%. So on entering Sleep the guardian also
drops the amp control (default: 0% + mute) and restores it on a genuine wake
or chat entry. The pre-sleep level is remembered in a small persistent file
so a guardian restart mid-sleep still restores the right level.

Since #53 ``VolumeController`` moves ``PCM`` *and* ``PCM,1`` together, so the
sleep fade already takes the amp to 0%; this module adds the *mute* switch
once the fade has finished (the fade's per-step ``unmute`` would otherwise
undo it), remembers the pre-sleep amp level, and restores it on wake (the
wake / chat ``restore_full`` then forces 100% as before). Nothing raises the
mixer while asleep: the chat re-assert loop and chat entry are refused in
SLEEPING, night-volume defers its morning restore while the guardian
publishes SLEEPING (and runs inside the subconscious, which is torn down in
Sleep), and the guardian refuses an amp restore while the sleep lock holds.

Knobs (read at call time):

* ``REACHY_AMP_CONTROL`` — amixer simple control (default ``PCM,1``);
  ``none``/``off``/empty-string disables the whole behaviour.
* ``REACHY_SLEEP_AMP_PCT`` — level on sleep (default 0; 0 also flips the
  mute switch).
* ``REACHY_WAKE_AMP_PCT`` — restore level when no pre-sleep level was saved
  (default 100).
* ``REACHY_AMP_PRE_SLEEP_FILE`` — path override for the saved level.

Mixer only: no motors, no robot connection. Never raises.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path

from ..core.state_paths import persistent_path
from .volume import VolumeController

log = logging.getLogger("sleep-amp")

ENV_AMP_CONTROL = "REACHY_AMP_CONTROL"
ENV_SLEEP_AMP_PCT = "REACHY_SLEEP_AMP_PCT"
ENV_WAKE_AMP_PCT = "REACHY_WAKE_AMP_PCT"
ENV_PRE_SLEEP_FILE = "REACHY_AMP_PRE_SLEEP_FILE"

DEFAULT_AMP_CONTROL = "PCM,1"
DEFAULT_SLEEP_AMP_PCT = 0
DEFAULT_WAKE_AMP_PCT = 100

_DISABLED = frozenset({"", "none", "off", "0", "false", "no", "disabled"})


def _pct_env(name: str, default: int) -> int:
    try:
        return max(0, min(100, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


def amp_control() -> str | None:
    """The amp control name, or None when the behaviour is disabled."""
    raw = os.environ.get(ENV_AMP_CONTROL)
    if raw is None:
        return DEFAULT_AMP_CONTROL
    raw = raw.strip()
    return None if raw.lower() in _DISABLED else raw


def pre_sleep_file() -> Path:
    return persistent_path(ENV_PRE_SLEEP_FILE, "amp-pre-sleep")


class SleepAmp:
    """Drop / restore the speaker-amp mixer control around Sleep."""

    def __init__(
        self,
        runner: Callable[[Sequence[str]], object] | None = None,
    ) -> None:
        self._runner = runner

    def _controller(self) -> VolumeController | None:
        ctl = amp_control()
        if ctl is None:
            return None
        return VolumeController(runner=self._runner, control=ctl)

    # ---- saved pre-sleep level ---------------------------------------------

    @staticmethod
    def saved_level() -> int | None:
        try:
            raw = pre_sleep_file().read_text(encoding="utf-8").strip()
            return max(0, min(100, int(raw)))
        except (FileNotFoundError, ValueError):
            return None
        except Exception:
            log.debug("amp pre-sleep read failed", exc_info=True)
            return None

    @staticmethod
    def _save_level(pct: int) -> None:
        try:
            p = pre_sleep_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
            tmp.write_text(str(int(pct)), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            log.debug("amp pre-sleep save failed (non-fatal)", exc_info=True)

    @staticmethod
    def _clear_saved() -> None:
        try:
            pre_sleep_file().unlink(missing_ok=True)
        except Exception:
            log.debug("amp pre-sleep clear failed (non-fatal)", exc_info=True)

    # ---- public API ---------------------------------------------------------

    def remember(self) -> int | None:
        """Save the current amp level (once per sleep — an existing save is
        kept) when it is above the sleep level. Call BEFORE the sleep fade.
        Returns the level read (or None)."""
        vc = self._controller()
        if vc is None:
            return None
        target = _pct_env(ENV_SLEEP_AMP_PCT, DEFAULT_SLEEP_AMP_PCT)
        cur = vc.current_percent()
        if cur is not None and cur > target and self.saved_level() is None:
            self._save_level(cur)
        return cur

    def down_for_sleep(self) -> bool:
        """Remember the current amp level (once per sleep) and drop it to the
        sleep level (0% => also muted). True iff amixer accepted the set."""
        vc = self._controller()
        if vc is None:
            return False
        target = _pct_env(ENV_SLEEP_AMP_PCT, DEFAULT_SLEEP_AMP_PCT)
        cur = self.remember()
        args = ["sset", vc.control, f"{target}%"]
        if target == 0:
            args.append("mute")
        ok = vc._amixer(*args) is not None
        log.info("sleep amp: %s -> %d%%%s (was %s, saved %s)", vc.control,
                 target, " muted" if target == 0 else "", cur, self.saved_level())
        return ok

    def restore(self) -> bool:
        """Restore the amp (saved pre-sleep level, else the wake default when
        the amp is still at the sleep level) and unmute. True iff amixer
        accepted a set."""
        vc = self._controller()
        if vc is None:
            return False
        saved = self.saved_level()
        if saved is None:
            # Nothing saved by a sleep: only lift the amp if it is still at
            # (or below) the sleep level — leave an operator-chosen awake
            # level alone.
            cur = vc.current_percent()
            sleep_pct = _pct_env(ENV_SLEEP_AMP_PCT, DEFAULT_SLEEP_AMP_PCT)
            if cur is not None and cur > sleep_pct:
                return False
        level = saved if saved is not None else _pct_env(
            ENV_WAKE_AMP_PCT, DEFAULT_WAKE_AMP_PCT)
        ok = vc.set_percent(level)  # set + unmute
        if ok:
            self._clear_saved()
        log.info("sleep amp: %s restored -> %d%% (%s)", vc.control, level,
                 "saved pre-sleep" if saved is not None else "wake default")
        return ok

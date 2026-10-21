"""ALSA playback-volume controller (amixer wrapper).

This is the runtime counterpart to ``bin/maybe-max-pcm.sh`` (M22.6, which
sets PCM to 100% at body-service start). Where that one-shot shell helper
just maxes the card on boot, this module lets the running app *move* the
volume — notably fade it down toward silence when the robot goes to sleep
and restore it on wake so the greeting is audible.

SCOPE — this touches the ALSA mixer ONLY:
  * NO motors, NO robot connection, NO audio playback.
  * The single-owner / SAFETY invariant is unaffected: the volume control
    is a system-wide ALSA mixer, not the robot link. We never open a robot
    connection here.

The control on this host is the simple mixer named ``PCM`` (verified:
``amixer sget PCM`` reports Front Left / Front Right Playback, which move
together). ``Master`` does not exist on this card — don't hard-code it.
The control is overridable via ``REACHY_VOLUME_CONTROL`` to keep a fresh
Pi (or a different sound card) working without a code change.

TESTABILITY:
  * Every amixer call goes through an INJECTED ``runner`` (defaults to a
    subprocess-based caller) so unit tests never shell out.
  * Fade timing goes through an injected ``sleep_fn`` + ``now_fn`` clock so
    tests are instant and deterministic.

FAILURE TOLERANCE (matches the shell helper's "always continue" stance):
  amixer may be absent on a dev/test box, the card may be mid-bring-up,
  etc. We NEVER raise on an amixer failure — we log and carry on. Volume
  is a nicety; it must never wedge the caller (sleep/wake hooks).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from typing import Callable, List, Optional, Sequence

log = logging.getLogger("volume")

# Chat silence-tool latch: when True, the guardian chat re-assert loop must
# NOT force 100%. Cleared on chat entry / hang-up restore / wake.
_chat_user_muted = False
_chat_user_muted_lock = threading.Lock()


def set_chat_user_muted(muted: bool) -> None:
    """Latch or clear the in-chat silence-tool mute (process-wide)."""
    global _chat_user_muted
    with _chat_user_muted_lock:
        _chat_user_muted = bool(muted)


def chat_user_muted() -> bool:
    """True iff the conversation silence tool has muted the speaker."""
    with _chat_user_muted_lock:
        return _chat_user_muted


# ---- defaults / env knobs -----------------------------------------------

# The simple-mixer control name. PCM is the playback control on this card
# (see module docstring + bin/maybe-max-pcm.sh). Override per-host with
# REACHY_VOLUME_CONTROL.
DEFAULT_CONTROL = "PCM"
ENV_CONTROL = "REACHY_VOLUME_CONTROL"

# fade_to_silence shape — both env-overridable so the sleep dip can be
# retuned without a code change.
ENV_FADE_STEPS = "REACHY_SLEEP_FADE_STEPS"
ENV_FADE_S = "REACHY_SLEEP_FADE_S"
DEFAULT_FADE_STEPS = 5
DEFAULT_FADE_S = 10.0


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# Matches the first ``[NN%]`` token in `amixer sget` output, e.g.
#   Front Left: Playback 0 [62%] [-12.00dB] [on]
_PERCENT_RE = re.compile(r"\[(\d+)%\]")


def _subprocess_runner(argv: Sequence[str]) -> "subprocess.CompletedProcess":
    """Default runner: actually invoke amixer.

    Returns the CompletedProcess so callers can inspect ``returncode`` /
    ``stdout``. Raises like ``subprocess.run`` would (e.g. FileNotFoundError
    when amixer is absent); VolumeController swallows that.
    """
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=5,
    )


class VolumeController:
    """Move the ALSA PCM playback volume via amixer.

    All mutation goes through ``set_percent`` so the unmute-on-set and
    failure-swallowing behaviour lives in exactly one place.
    """

    def __init__(
        self,
        runner: Optional[Callable[[Sequence[str]], object]] = None,
        control: Optional[str] = None,
    ) -> None:
        self._run = runner if runner is not None else _subprocess_runner
        self.control = control or os.environ.get(ENV_CONTROL, DEFAULT_CONTROL)

    # ---- low-level amixer plumbing --------------------------------------

    def _amixer(self, *args: str) -> Optional[object]:
        """Run ``amixer <args>`` through the injected runner.

        Returns the runner's result on success, or ``None`` if the runner
        raised OR reported a non-zero returncode. NEVER raises.
        """
        argv = ["amixer", *args]
        try:
            result = self._run(argv)
        except Exception:
            log.warning("amixer %s failed (raised) — continuing", " ".join(args))
            return None
        # A returncode attr is best-effort: fake runners in tests may return
        # a bare object/string. Treat "has a nonzero returncode" as failure;
        # absence of the attr means "assume ok".
        rc = getattr(result, "returncode", 0)
        if rc:
            log.warning("amixer %s rc=%s — continuing", " ".join(args), rc)
            return None
        return result

    # ---- public API -----------------------------------------------------

    def _controls_to_touch(self) -> List[str]:
        """ALSA mixer names to move together.

        Reachy's card exposes both ``PCM,0`` and ``PCM,1``. Setting only the
        bare ``PCM`` name (index 0) left the heard path on ``PCM,1`` untouched
        (or vice versa). When ``self.control`` has no comma we touch the base
        name and ``{name},1``. An explicit ``PCM,0`` / env override with an
        index stays single-control.
        """
        c = self.control
        if "," in c:
            return [c]
        dual = os.environ.get("REACHY_VOLUME_DUAL", "1").strip().lower()
        if dual in ("0", "false", "no", "off"):
            return [c]
        return [c, f"{c},1"]

    def set_percent(self, p: int) -> bool:
        """Set the control(s) to ``p`` percent (clamped 0..100) and unmute.

        Touches both PCM indices by default (see ``_controls_to_touch``).
        ``unmute`` is appended so any earlier mute is lifted when we raise
        the level — otherwise restoring volume on wake would be silent.
        Returns True if at least one amixer call succeeded. Never raises.
        """
        p = max(0, min(100, int(p)))
        ok_any = False
        for ctl in self._controls_to_touch():
            result = self._amixer("sset", ctl, f"{p}%", "unmute")
            if result is not None:
                ok_any = True
        return ok_any

    def current_percent(self) -> Optional[int]:
        """Read the current level via ``amixer sget`` → int percent, or None.

        When dual PCM is enabled, returns the **minimum** of the readable
        controls so a quiet PCM,0 with a loud PCM,1 (or the reverse) still
        looks quiet to chat re-assert / night dim. Never raises.
        """
        vals: List[int] = []
        for ctl in self._controls_to_touch():
            result = self._amixer("sget", ctl)
            if result is None:
                continue
            out = getattr(result, "stdout", "") or ""
            m = _PERCENT_RE.search(out)
            if not m:
                log.warning("could not parse percent from amixer sget %s", ctl)
                continue
            vals.append(int(m.group(1)))
        if not vals:
            return None
        return min(vals)

    def fade(
        self,
        target: int,
        steps: int,
        total_s: float,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.monotonic,
        cancel_fn: Callable[[], bool] = lambda: False,
    ) -> None:
        """Glide the volume from its current level toward ``target``.

        Moves in ``steps`` roughly-equal increments, calling ``set_percent``
        at each step and sleeping ``total_s / steps`` between steps. Before
        every step we consult ``cancel_fn()`` — if it returns True we STOP
        EARLY and leave the volume wherever the last applied step put it
        (used so a wake mid-fade-to-silence doesn't keep diving).

        Deterministic given the injected ``sleep_fn`` / ``now_fn``. ``now_fn``
        is accepted for symmetry / future pacing and to keep the signature
        clock-driven; the step math itself is count-based, not wall-clock,
        so a fake clock makes the walk exactly reproducible.
        """
        target = max(0, min(100, int(target)))
        steps = int(steps)
        if steps <= 0:
            # Degenerate: nothing to walk. Honour cancel, else jump to target.
            if not cancel_fn():
                self.set_percent(target)
            return

        start = self.current_percent()
        if start is None:
            # Couldn't read where we are — we can't interpolate a smooth
            # ramp. Respect cancel, otherwise jump straight to target so the
            # caller's intent (e.g. silence) is still honoured.
            if not cancel_fn():
                self.set_percent(target)
            return

        per_step_sleep = total_s / steps
        # Precompute the integer level at each of the `steps` waypoints so a
        # start==target (or tiny delta) fade still emits exactly `steps`
        # set_percent calls and lands precisely on target at the end.
        levels: List[int] = []
        for i in range(1, steps + 1):
            frac = i / steps
            levels.append(round(start + (target - start) * frac))

        for level in levels:
            if cancel_fn():
                # Stop early: leave volume where the previous step left it.
                log.debug("fade cancelled — leaving volume as-is")
                return
            self.set_percent(level)
            sleep_fn(per_step_sleep)

    def fade_to_silence(
        self,
        cancel_fn: Callable[[], bool] = lambda: False,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        """Fade to 0 over the env-tuned step count / duration, cancellable.

        Steps  ← REACHY_SLEEP_FADE_STEPS (default 5)
        Seconds← REACHY_SLEEP_FADE_S     (default 10.0)

        The env reads happen here (not at import) so tests can
        ``monkeypatch.setenv(...)`` before the call.
        """
        steps = _env_int(ENV_FADE_STEPS, DEFAULT_FADE_STEPS)
        total_s = _env_float(ENV_FADE_S, DEFAULT_FADE_S)
        self.fade(
            0,
            steps,
            total_s,
            sleep_fn=sleep_fn,
            now_fn=now_fn,
            cancel_fn=cancel_fn,
        )

    def restore_full(self) -> bool:
        """Snap to the preferred (night-capped) level immediately and unmute.

        Used on wake / chat entry. Clears the chat silence-tool latch so a
        prior hush cannot keep the re-assert loop suppressed after a new
        wake. No fade — we want the greeting audible right away. Never raises.
        """
        set_chat_user_muted(False)
        return self.set_percent(raise_target_percent())


def raise_target_percent(now=None) -> int:
    """Speaker level for a wake/chat raise: preferred %, capped at night.

    Issue #123: inside the quiet-hours window this is the night
    ``volume_pct`` (never a jump to 100%). Outside the window this is the
    owner's preferred level (default 100%). Never raises.
    """
    pct = 100
    try:
        from ..core import user_settings
        pct = int(user_settings.get("volume_pct", 100))
    except Exception:
        pct = 100
    try:
        from . import night_volume
        pct = night_volume.cap_raise(pct, now=now)
    except Exception:
        pass
    try:
        return max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        return 100

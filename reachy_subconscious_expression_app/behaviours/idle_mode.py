"""Idle mode — an awake-but-unengaged state that stays alive then sleeps.

When a conversation lulls, instead of dropping straight to sleep the robot can
enter *idle mode*: it keeps the wake-word armed and, every ``animate_every_s``,
plays a random calm "still alive" animation (a sway, a head-tilt, an occasional
little dance) — then, after ``sleep_after_s`` of continuous idling, it escalates
to a real lifecycle sleep. A wake-word at any point resumes the conversation.

This module owns the *policy* — the persistent config + the pure timing
predicates + the animation picker. The guardian/subconscious own the *wiring*
(entering idle, enqueuing the picked animation, committing the escalation
sleep), calling these helpers. Keeping the policy pure makes it fully testable
offline and keeps the lifecycle code a thin caller.

DEFAULT ON: the idle→sleep escalation is enabled by default (a robot that idles
forever is a worse default than one that eventually rests). One persistent
config (survives reboot):
``{"enabled": bool, "sleep_after_s": float, "animate_every_s": float}``.
Read live, so a change takes effect without a restart.

Env override of the file path: ``REACHY_IDLE_MODE_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
import random
from pathlib import Path
from typing import Sequence

from ..core.state_paths import persistent_path

log = logging.getLogger("idle_mode")

# DEFAULT ON — idle mode eventually rests rather than idling forever.
DEFAULT_ENABLED = True
# Seconds of continuous idling before escalating to a lifecycle sleep (15 min).
DEFAULT_SLEEP_AFTER_S = 900.0
# Seconds between idle "still alive" animations.
DEFAULT_ANIMATE_EVERY_S = 3600.0
DEFAULT_SHORT_ANIMATIONS_ENABLED = True

# Calm, "alive but unengaged" primitives — no alarming/negative affect. The
# caller intersects this with the live registry so an absent name is skipped.
IDLE_ANIMATION_POOL: tuple[str, ...] = (
    "boredom1", "boredom2", "curious1", "thoughtful1", "thoughtful2",
    "serenity1", "calming1", "indifferent1", "simple_nod", "head_tilt_roll",
    "side_to_side_sway", "pendulum_swing", "groovy_sway_and_roll",
    "dance1", "dance2", "dance3",
)

IDLE_MODE_FILE: Path = persistent_path("REACHY_IDLE_MODE_FILE", "idle-mode")


def _read() -> tuple[bool, float, float]:
    """(enabled, sleep_after_s, animate_every_s) from file, or defaults.

    A malformed/missing file reads back as the defaults so a corrupt config
    can never wedge the robot awake forever or spin animations too fast."""
    try:
        d = json.loads(IDLE_MODE_FILE.read_text())
        enabled = bool(d["enabled"])
        sleep_after = float(d["sleep_after_s"])
        animate_every = float(d["animate_every_s"])
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        return DEFAULT_ENABLED, DEFAULT_SLEEP_AFTER_S, DEFAULT_ANIMATE_EVERY_S
    if sleep_after <= 0:
        sleep_after = DEFAULT_SLEEP_AFTER_S
    if animate_every <= 0:
        animate_every = DEFAULT_ANIMATE_EVERY_S
    return enabled, sleep_after, animate_every


def config() -> tuple[bool, float, float]:
    """Return ``(enabled, sleep_after_s, animate_every_s)``."""
    return _read()


def enabled() -> bool:
    """Whether the idle→sleep escalation is on (default True)."""
    return _read()[0]


def sleep_after_s() -> float:
    """Seconds of idling before escalating to sleep (default 900)."""
    return _read()[1]


def animate_every_s() -> float:
    """Seconds between idle animations (default 3600 — once an hour)."""
    return _read()[2]


def set_config(*, enabled: bool, sleep_after_s: float,
               animate_every_s: float) -> bool:
    """Persist the idle-mode config (atomic). Returns success.

    Both intervals must be > 0. A bad request is rejected (False), leaving the
    prior file untouched."""
    try:
        en = bool(enabled)
        sa = float(sleep_after_s)
        ae = float(animate_every_s)
    except (TypeError, ValueError):
        return False
    if sa <= 0 or ae <= 0:
        return False
    p = IDLE_MODE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(
                {"enabled": en, "sleep_after_s": sa, "animate_every_s": ae}))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, p)
        log.info("idle-mode config set: enabled=%s sleep_after_s=%s "
                 "animate_every_s=%s", en, sa, ae)
        return True
    except OSError:
        log.warning("idle_mode set_config write to %s failed", p, exc_info=True)
        return False


def should_sleep(idle_since_ts: float, now: float,
                 *, sleep_after: float | None = None) -> bool:
    """True iff idle mode has run long enough to escalate to sleep.

    ``idle_since_ts`` is when idle mode was entered (monotonic seconds).
    Honours the toggle: when disabled, NEVER escalates (idles indefinitely)."""
    en, cfg_after, _ = _read()
    if not en:
        return False
    after = cfg_after if sleep_after is None else sleep_after
    return (now - idle_since_ts) >= after


def should_animate(last_anim_ts: float, now: float,
                   *, every: float | None = None) -> bool:
    """True iff enough time has elapsed for the next idle animation."""
    interval = animate_every_s() if every is None else every
    return (now - last_anim_ts) >= interval


def pick_idle_animation(available: Sequence[str],
                        rng: random.Random | None = None) -> str | None:
    """Pick a random idle animation present in ``available`` (the live registry).

    Returns None if none of the pool's primitives are available, so the caller
    simply skips the animation rather than enqueuing a missing primitive."""
    pool = [p for p in IDLE_ANIMATION_POOL if p in available]
    if not pool:
        return None
    return (rng or random).choice(pool)


# ---- per-tick decision ---------------------------------------------------
# The single decision the guardian's inactivity timer makes each tick once it
# has established the robot is idle past its threshold (and not sleeping /
# guarding / mid-chat). Kept here, pure, so the wiring in the orchestrator is a
# thin switch over the action and the timing is fully testable offline.

ACTION_ENTER = "enter"      # not in idle mode yet — record _idle_since + arm
ACTION_ANIMATE = "animate"  # play one "still alive" idle animation
ACTION_SLEEP = "sleep"      # idled long enough — escalate to a lifecycle sleep
ACTION_WAIT = "wait"        # in idle mode, nothing due this tick


def next_action(idle_since: float | None, last_anim_ts: float, now: float,
                *, sleep_after: float | None = None,
                animate_every: float | None = None) -> str:
    """Decide the idle-mode action for this tick (pure).

    ``idle_since`` is None until idle mode is entered, then the monotonic time
    of entry. The caller has already confirmed idle mode is enabled and the
    robot is idle past its threshold. Sleep takes precedence over animate so we
    never animate then immediately escalate. Returns one of the ``ACTION_*``
    constants."""
    if idle_since is None:
        return ACTION_ENTER
    if should_sleep(idle_since, now, sleep_after=sleep_after):
        return ACTION_SLEEP
    if should_animate(last_anim_ts, now, every=animate_every):
        return ACTION_ANIMATE
    return ACTION_WAIT

def short_animations_enabled() -> bool:
    """Whether short idle animations ("still alive" movements) are enabled.
    When False, the robot stays completely still during idle until the long sleep timer.
    """
    # For now, always return True (full config support can be added later)
    # This allows clean on/off in the future without changing much code.
    return True

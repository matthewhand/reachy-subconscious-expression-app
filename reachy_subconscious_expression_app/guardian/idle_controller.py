"""Idle-mode sequencing — the first collaborator extracted from ``Guardian``.

``guardian/orchestrator.py`` is a ~3k-line god-object that owns lifecycle, wake
routing, guard coordination, idle mode, notification injection and more, reached
from several threads under one lock. This module is the first, lowest-risk slice
of decomposing it: the idle-mode state + per-tick sequencing move here, behind a
small injected-actions seam, so they unit-test without constructing a Guardian.

The *policy* (the timing predicates + the animation picker) already lives in
``behaviours.idle_mode``; this owns only the small mutable state — when idle mode
was entered and when it last animated — and turns ``idle_mode.next_action`` into
the four side effects the guardian actually performs. The guardian holds one
``IdleController`` and passes its real methods as :class:`IdleActions`; tests
pass fakes. No motor / queue / lifecycle coupling leaks in beyond those four
callables.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from ..behaviours import autosleep, idle_mode

log = logging.getLogger("idle_controller")


@dataclass(frozen=True)
class IdleActions:
    """The side effects the controller drives, injected by the caller.

    Keeping these as callables (rather than a back-reference to the Guardian) is
    what lets the controller be tested in isolation and keeps the coupling
    surface to exactly these four operations."""

    sleep: Callable[[str], object]        # commit a lifecycle sleep (reason)
    touch: Callable[[], object]           # keep the activity clock fresh
    arm_wake_word: Callable[[], object]   # keep the path back to a chat open
    animate: Callable[[], object]         # enqueue one idle "still alive" gesture


class IdleController:
    """Owns idle-mode state + the per-tick decision (extracted from Guardian).

    ``since`` is None when NOT in idle mode, else the monotonic time idle mode
    was entered; ``last_anim`` is the monotonic time of the last idle animation.
    Both are reset on a genuine wake / returning activity via :meth:`reset` so a
    full fresh idle window must elapse again.
    """

    def __init__(self) -> None:
        self.since: float | None = None
        self.last_anim: float = 0.0

    def reset(self) -> None:
        """Leave idle mode (activity returned or a wake fired)."""
        self.since = None

    def step(self, now: float, actions: IdleActions, *,
             idle_enabled: bool | None = None,
             autosleep_enabled: bool | None = None) -> str:
        """One idle decision + action.

        The caller has already established the robot is idle past its threshold
        and not SLEEPING / guarding / mid-chat. ``idle_enabled`` /
        ``autosleep_enabled`` default to the live toggles (injectable for tests).
        Returns the action string — an ``idle_mode.ACTION_*`` value, or
        ``"autosleep"`` / ``"stay"`` on the idle-mode-off fallback path.
        """
        if idle_enabled is None:
            idle_enabled = idle_mode.enabled()
        if autosleep_enabled is None:
            autosleep_enabled = autosleep.enabled()

        if not idle_enabled:
            # Idle mode off — preserve the historical autosleep behaviour: sleep
            # when auto-sleep is on, else keep the activity clock fresh so the
            # robot simply stays awake (and re-enabling auto-sleep starts a clean
            # idle window rather than sleeping the instant it's turned back on).
            if autosleep_enabled:
                log.info("inactivity-timer: idle — sleeping (autosleep)")
                actions.sleep("inactivity-timer")
                return "autosleep"
            actions.touch()
            return "stay"

        action = idle_mode.next_action(self.since, self.last_anim, now)
        if action == idle_mode.ACTION_ENTER:
            self.since = now
            self.last_anim = now  # first animation one cadence later, not instant
            actions.arm_wake_word()
            log.info("idle-mode: entering (sleep_after=%.0fs, animate_every=%.0fs)",
                     idle_mode.sleep_after_s(), idle_mode.animate_every_s())
        elif action == idle_mode.ACTION_SLEEP:
            log.info("idle-mode: idled %.0fs — escalating to sleep",
                     now - (self.since or now))
            self.since = None  # cleared so the next wake starts a clean window
            actions.sleep("idle-mode")
        elif action == idle_mode.ACTION_ANIMATE:
            actions.animate()
            self.last_anim = now
        return action

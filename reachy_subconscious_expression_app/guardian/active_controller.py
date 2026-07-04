"""Active-mode sequencing — self-initiate on noise, exit if no one is there.

The collaborator that turns the ``behaviours.active_mode`` policy into the
guardian's side effects. Two decision points:

* :meth:`on_noise_sample` — fed the live ambient-noise band each tick. While the
  robot is idle and active mode is on, an upward band breach (someone spoke into
  a quiet room) plays a chime, self-initiates a conversation (no wake word), and
  turns the webcam on to start looking for a person.
* :meth:`on_presence_tick` — fed the webcam person-detection result while
  engaged. A sighting keeps the conversation alive (and re-arms the window); no
  one seen for ``presence_grace_s`` means the noise was spurious, so it
  terminates the conversation, turns the camera off, and arms a cooldown lockout.

Holds only the small mutable state (the previous noise band, whether we are
self-engaged, the last sighting, the cooldown stamp); all motor/camera/lifecycle
coupling is the five injected :class:`ActiveModeActions` callables, so it unit-
tests with no guardian, no camera, no motors. Times are ``time.monotonic()``
seconds, supplied by the caller.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from ..behaviours import active_mode

log = logging.getLogger("active_controller")


@dataclass(frozen=True)
class ActiveModeActions:
    """The side effects the controller drives, injected by the caller."""

    chime: Callable[[], object]                   # play the "entering active mode" cue
    start_conversation: Callable[[], object]      # self-initiate (synthetic wake)
    start_detection: Callable[[], object]         # webcam on; begin person detection
    stop_detection: Callable[[], object]          # webcam off
    terminate_conversation: Callable[[], object]  # end the spurious conv -> idle
    play_dance: Callable[[], object]              # play dance (when person detected in active)


class ActiveModeController:
    """Owns active-mode state + the engage/abort decisions (extracted seam)."""

    def __init__(self) -> None:
        self.prev_class: str | None = None      # last noise band (for edge detection)
        self.active: bool = False               # currently self-engaged?
        self.engaged_since: float | None = None
        self.last_person_seen_ts: float | None = None
        self.last_abort_ts: float | None = None  # cooldown anchor

    def reset(self) -> None:
        """Leave active mode cleanly — the conversation ended (naturally, or a
        real wake superseded it). Does NOT arm the cooldown (that is only for a
        spurious no-person abort)."""
        self.active = False
        self.engaged_since = None
        self.last_person_seen_ts = None

    def on_noise_sample(self, cur_class: str, now: float, *, idle: bool,
                        actions: ActiveModeActions,
                        mode_enabled: bool | None = None) -> str:
        """One ambient-noise tick. Returns the action taken:
        ``engage`` | ``cooldown`` | ``watch``.

        ``idle`` is True only when the robot is awake-but-idle (state IDLE, not
        chat/guard/sleep) — the controller never self-engages otherwise.
        ``mode_enabled`` defaults to the live toggle (injectable for tests)."""
        enabled = active_mode.enabled() if mode_enabled is None else mode_enabled
        prev = self.prev_class
        self.prev_class = cur_class  # always track, so the next edge is real

        if not enabled or self.active or not idle:
            return "watch"
        if active_mode.in_cooldown(self.last_abort_ts, now):
            return "cooldown"
        if prev is None:
            return "watch"  # need a baseline band before an edge can be detected
        if not active_mode.is_upward_breach(prev, cur_class):
            return "watch"

        # Upward breach into the idle room — self-engage.
        self.active = True
        self.engaged_since = now
        self.last_person_seen_ts = now
        log.info("active-mode: noise breach %s->%s — self-engaging (no wake word)",
                 prev, cur_class)
        actions.chime()
        actions.start_conversation()
        actions.start_detection()
        return "engage"

    def on_presence_tick(self, person_seen: bool, now: float, *,
                         actions: ActiveModeActions) -> str:
        """One webcam person-detection tick while engaged. Returns:
        ``present`` | ``abort`` | ``waiting`` | ``idle`` (not engaged)."""
        if not self.active:
            return "idle"
        if person_seen:
            self.last_person_seen_ts = now
            return "present"
        if active_mode.should_abort(self.last_person_seen_ts or now, now):
            log.info("active-mode: no person seen for the grace window — "
                     "spurious trigger, returning to idle")
            actions.terminate_conversation()
            actions.stop_detection()
            self.active = False
            self.engaged_since = None
            self.last_abort_ts = now
            return "abort"
        return "waiting"

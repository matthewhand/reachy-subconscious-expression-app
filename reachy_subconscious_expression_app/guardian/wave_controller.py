"""Wave-to-chat sequencing — detector + toggle + cooldown -> side effects.

Turns pose samples into the guardian's wave-back + chat start (issue #48).
All robot coupling is the two injected :class:`WaveActions` callables, so it
unit-tests with no guardian, camera or motors. Times are monotonic seconds
supplied by the caller.

Cooldown anchor = the LATER of the last trigger and the last time the robot
was busy (ineligible: chatting / guarding / asleep). That covers both "wave
twice" and "wave goodbye as the chat ends" without a separate rule.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Callable, Optional, Sequence

from ..behaviours.wave_detector import Keypoint, WaveDetector

log = logging.getLogger("wave_controller")

# on_pose() outcomes
DISABLED = "disabled"
INELIGIBLE = "ineligible"
WATCH = "watch"
COOLDOWN = "cooldown"
TRIGGERED = "triggered"


@dataclass(frozen=True)
class WaveActions:
    """Side effects fired (in order) when a wave is accepted."""

    greet: Callable[[], object]       # wave-back / greeting animation (+ line)
    start_chat: Callable[[], object]  # enter conversation (chat) mode


class WaveToChatController:
    def __init__(self, detector: Optional[WaveDetector] = None) -> None:
        self.detector = detector or WaveDetector()
        self.last_trigger_ts: Optional[float] = None
        self.last_busy_ts: Optional[float] = None
        self.triggers = 0

    def set_min_waves(self, n: int) -> None:
        """Apply the live ``min_waves`` setting (no-op when unchanged)."""
        if n != self.detector.params.min_reversals:
            self.detector.params = replace(self.detector.params, min_reversals=int(n))
            self.detector.reset()

    def in_cooldown(self, now: float, cooldown_s: float) -> bool:
        anchors = [a for a in (self.last_trigger_ts, self.last_busy_ts) if a is not None]
        return bool(anchors) and (now - max(anchors)) < cooldown_s

    def on_pose(self, keypoints: Optional[Sequence[Keypoint]], now: float, *,
                enabled: bool, eligible: bool, cooldown_s: float,
                actions: Optional[WaveActions]) -> str:
        """One tick. ``keypoints`` is the primary person's COCO-17 set (or
        None). ``eligible`` is True only while awake-but-idle in Active mode.
        Returns one of the module-level outcome strings."""
        if not enabled:
            self.detector.reset()
            return DISABLED
        if not eligible:
            self.detector.reset()
            self.last_busy_ts = now
            return INELIGIBLE
        if not self.detector.update(keypoints, now):
            return WATCH
        if self.in_cooldown(now, cooldown_s):
            log.debug("wave-to-chat: wave ignored (cooldown %.0fs)", cooldown_s)
            return COOLDOWN
        self.last_trigger_ts = now
        self.triggers += 1
        log.info("wave-to-chat: wave detected — waving back and starting chat")
        if actions is not None:
            try:
                actions.greet()
            except Exception:
                log.exception("wave-to-chat greet failed (continuing to chat)")
            actions.start_chat()
        return TRIGGERED

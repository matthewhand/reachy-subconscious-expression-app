"""Wrap a Move so ``play_move`` honours intensity and never steps the first frame.

``prepare_move`` scales ``evaluate()`` around rest. ``play_move`` always passes
``initial_goto_duration >= MIN_INITIAL_GOTO_S`` (never 0).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from .ease import MIN_INITIAL_GOTO_S, clamp_goto_duration
from .scale import rest_from_reachy, scale_head, scale_scalar, scale_vec

log = logging.getLogger("motion.playback")


class ScaledMove:
    """Duck-typed SDK Move: same clip, scaled around rest."""

    def __init__(
        self,
        move: Any,
        *,
        intensity: float = 1.0,
        antenna_scale: float = 1.0,
        rest: Optional[tuple[Any, Any, Any]] = None,
    ) -> None:
        self._move = move
        self.intensity = float(intensity)
        self.antenna_scale = float(antenna_scale)
        self._rest = rest
        self._start: tuple[Any, Any, Any] | None = None
        try:
            self._start = tuple(move.evaluate(0.0))  # type: ignore[misc]
        except Exception:
            self._start = None
        if self._rest is None:
            self._rest = self._start

    @property
    def duration(self) -> float:
        try:
            return float(self._move.duration)
        except Exception:
            return 1.0

    @property
    def sound_path(self):
        return getattr(self._move, "sound_path", None)

    def evaluate(self, t: float):
        head, antennas, body_yaw = self._move.evaluate(t)
        start = self._start or (head, antennas, body_yaw)
        rest = self._rest or start
        sh, sa, sy = start
        rh, ra, ry = rest
        return (
            scale_head(head, start=sh, rest=rh, intensity=self.intensity),
            scale_vec(antennas, start=sa, rest=ra, intensity=self.antenna_scale),
            scale_scalar(body_yaw, start=sy, rest=ry, intensity=self.intensity),
        )

    def __getattr__(self, name: str):
        return getattr(self._move, name)


def prepare_move(
    move: Any,
    *,
    intensity: float = 1.0,
    antenna_scale: float = 1.0,
    rest: Optional[tuple[Any, Any, Any]] = None,
) -> Any:
    """Return ``move`` wrapped so evaluate() is scaled; pass-through if it can't."""
    if move is None or not callable(getattr(move, "evaluate", None)):
        return move
    try:
        return ScaledMove(
            move, intensity=intensity, antenna_scale=antenna_scale, rest=rest,
        )
    except Exception:
        log.debug("prepare_move wrap failed; playing raw clip", exc_info=True)
        return move


def play_move(
    reachy: Any,
    move: Any,
    *,
    sound: bool = True,
    initial_goto_duration: float | None = None,
) -> None:
    """Call ``reachy.play_move`` with a non-zero first-frame ease.

    Never passes ``initial_goto_duration=0``. Falls back through the historical
    ``sound=`` / positional signatures so test doubles keep working.
    """
    goto = clamp_goto_duration(initial_goto_duration)
    try:
        reachy.play_move(move, sound=sound, initial_goto_duration=goto)
        return
    except TypeError:
        pass
    try:
        reachy.play_move(move, sound=sound)
        return
    except TypeError:
        reachy.play_move(move)


# Re-export so callers can ``from ..motion.playback import rest_from_reachy``.
rest_from_reachy = rest_from_reachy

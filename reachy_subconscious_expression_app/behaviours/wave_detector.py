"""Waving-hand detector — pure logic over pose keypoints (issue #48).

Fed one COCO-17 keypoint set per camera sample (the primary person, as
produced by a ``yolov8n-pose`` pass), it decides whether that person is
*waving*: a wrist held **above its shoulder** that swings side to side.

A wave is counted as a zig-zag of the wrist's horizontal position:

* Only samples where the wrist is confidently above the shoulder count. A
  wrist confidently *below* the shoulder breaks the run (people gesture while
  talking or swing their arms walking — that is not a wave). Low-confidence
  samples are skipped without breaking the run (one blurry frame mid-wave
  should not reset it).
* Horizontal positions are normalised by shoulder width, so the same wave
  reads the same whether the person is 1 m or 4 m from the camera.
* A *reversal* is counted when the wrist moves back from its latest extreme by
  at least ``min_swing`` shoulder-widths (hysteresis, so keypoint jitter on a
  static raised hand never counts).
* ``min_reversals`` reversals inside ``window_s`` seconds triggers.

Sample-rate agnostic: on the Pi CM4 a pose pass is ~0.5 s, so the runtime
feeds ~2 samples/s while a hand is up. The defaults (2 reversals within 4 s,
swing >= 0.25 shoulder widths) are tuned for that rate.

Pure + deterministic: no camera, no model, no clock — the caller passes
``t`` (seconds, monotonic). Unit-tested on synthetic keypoint sequences.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import Optional, Sequence

log = logging.getLogger("wave_detector")

# COCO-17 keypoint indices (ultralytics pose order).
NOSE = 0
L_SHOULDER = 5
R_SHOULDER = 6
L_WRIST = 9
R_WRIST = 10
NUM_KEYPOINTS = 17

# A keypoint is (x, y, confidence) in image pixels; y grows DOWNWARD.
Keypoint = Sequence[float]

SIDES: dict[str, tuple[int, int]] = {
    "left": (L_WRIST, L_SHOULDER),
    "right": (R_WRIST, R_SHOULDER),
}


@dataclass(frozen=True)
class WaveParams:
    """Tunables. Defaults suit ~2 samples/s on the Pi."""

    min_reversals: int = 2       # direction changes needed (2 => 3 swings)
    window_s: float = 4.0        # all reversals must fall inside this window
    min_swing: float = 0.25      # shoulder-widths of travel per counted swing
    min_conf: float = 0.4        # keypoint confidence floor
    raise_margin: float = 0.0    # wrist must be above shoulder by this * width
    min_shoulder_px: float = 8.0  # ignore people too small / side-on to measure


def count_reversals(xs: Sequence[float], min_swing: float) -> int:
    """Count direction reversals in ``xs`` with ``min_swing`` hysteresis.

    Zig-zag scan: the first move of at least ``min_swing`` (from the running
    min or max) establishes a direction; afterwards each pull-back of at least
    ``min_swing`` from the latest extreme counts one reversal. Jitter smaller
    than ``min_swing`` never counts.
    """
    if len(xs) < 2 or min_swing <= 0:
        return 0
    direction = 0
    lo = hi = ext = float(xs[0])
    reversals = 0
    for raw in xs[1:]:
        x = float(raw)
        if direction == 0:
            lo = min(lo, x)
            hi = max(hi, x)
            if x - lo >= min_swing:
                direction, ext = 1, x
            elif hi - x >= min_swing:
                direction, ext = -1, x
            continue
        if direction == 1:
            if x > ext:
                ext = x
            elif ext - x >= min_swing:
                reversals += 1
                direction, ext = -1, x
        else:
            if x < ext:
                ext = x
            elif x - ext >= min_swing:
                reversals += 1
                direction, ext = 1, x
    return reversals


class WaveDetector:
    """Stateful wave detector for ONE tracked person (the primary subject)."""

    def __init__(self, params: Optional[WaveParams] = None) -> None:
        self.params = params or WaveParams()
        self._hist: dict[str, deque[tuple[float, float]]] = {
            side: deque() for side in SIDES
        }
        self._raised: dict[str, bool] = {side: False for side in SIDES}

    # -- state --------------------------------------------------------------
    def reset(self) -> None:
        """Forget all history (after a trigger, or when detection pauses)."""
        for side in SIDES:
            self._hist[side].clear()
            self._raised[side] = False

    @property
    def hand_raised(self) -> bool:
        """True iff the latest sample had a wrist confidently above a shoulder.

        The runtime uses this to sample faster ("burst") while a wave may be
        in progress and slowly otherwise, to keep CPU low."""
        return any(self._raised.values())

    # -- core ---------------------------------------------------------------
    def _ok(self, kp: Keypoint) -> bool:
        return len(kp) >= 3 and float(kp[2]) >= self.params.min_conf

    def update(self, keypoints: Optional[Sequence[Keypoint]], t: float) -> bool:
        """Feed one sample. Returns True exactly when a wave is recognised.

        ``keypoints``: 17 ``(x, y, conf)`` triples for the primary person, or
        ``None`` when no person was found (history ages out; not a reset, so a
        single missed frame mid-wave is tolerated).
        """
        p = self.params
        self._expire(t)
        if keypoints is None or len(keypoints) < NUM_KEYPOINTS:
            for side in SIDES:
                self._raised[side] = False
            return False
        ls, rs = keypoints[L_SHOULDER], keypoints[R_SHOULDER]
        nose = keypoints[NOSE]
        if self._ok(ls) and self._ok(rs):
            width = abs(float(ls[0]) - float(rs[0]))
            mid_x = (float(ls[0]) + float(rs[0])) / 2.0
        elif (self._ok(ls) or self._ok(rs)) and self._ok(nose):
            # Side-on (far shoulder occluded): nose = body midline, and the
            # near shoulder is ~half a shoulder width from it.
            sh = ls if self._ok(ls) else rs
            width = 2.0 * abs(float(sh[0]) - float(nose[0]))
            mid_x = float(nose[0])
        else:
            for side in SIDES:
                self._raised[side] = False
            return False
        if width < p.min_shoulder_px:
            for side in SIDES:
                self._raised[side] = False
            return False

        fired = False
        for side, (wi, si) in SIDES.items():
            wrist, shoulder = keypoints[wi], keypoints[si]
            if not (self._ok(wrist) and self._ok(shoulder)):
                # Unsure where the hand is: skip, keep the run alive.
                self._raised[side] = False
                continue
            above = float(wrist[1]) < float(shoulder[1]) - p.raise_margin * width
            if not above:
                # Confidently lowered: the wave (if any) is over.
                self._hist[side].clear()
                self._raised[side] = False
                continue
            self._raised[side] = True
            self._hist[side].append((t, (float(wrist[0]) - mid_x) / width))
            xs = [x for _t, x in self._hist[side]]
            if count_reversals(xs, p.min_swing) >= p.min_reversals:
                log.info("wave detected (%s hand, %d samples over %.1fs)",
                         side, len(xs), t - self._hist[side][0][0])
                fired = True
                break
        if fired:
            self.reset()
        return fired

    def _expire(self, t: float) -> None:
        horizon = t - self.params.window_s
        for hist in self._hist.values():
            while hist and hist[0][0] < horizon:
                hist.popleft()

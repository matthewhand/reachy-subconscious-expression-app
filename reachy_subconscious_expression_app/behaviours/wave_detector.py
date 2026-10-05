"""Waving-hand detector — pure logic over pose keypoints (issue #48).

Fed one COCO-17 keypoint set per camera sample (the primary person, as
produced by a ``yolov8n-pose`` pass), it decides whether that person is
*waving*: a hand held up (roughly shoulder height or higher) that swings side
to side.

A wave is counted as a zig-zag of the raised hand's position:

* **Raised gate.** Live dumps (a person seated at a desk, close to the camera,
  often side-on) showed a real desk wave keeps the wrist *around* shoulder
  height — from slightly above to ~0.7 shoulder-widths below the shoulder
  line — while hands resting on the desk sit >= ~0.85 widths below. So a wrist
  counts as raised when it is above ``shoulder_y + wrist_tolerance * width``
  and not below its own elbow (forearm up). When the wrist is missing or
  low-confidence (raised out of the top of the frame, motion blur) the
  **elbow** stands in: an elbow at/above the shoulder line means the arm is up,
  and the elbow's horizontal position is used for the oscillation.
* A hand confidently *well below* the gate (``lowered_tolerance``) breaks the
  run (people gesture while talking, reach for a glass — not a wave). Samples
  in between, and low-confidence samples, are skipped without breaking it.
* Positions are normalised by shoulder width (a running median, since the
  keypoint width of a side-on person jitters a lot), so the same wave reads
  the same whether the person is 1 m or 4 m from the camera.
* A *reversal* is counted when the hand moves back from its latest extreme by
  at least ``min_swing`` shoulder-widths (hysteresis, so keypoint jitter on a
  static raised hand never counts). Reversals are counted on the horizontal
  AND the vertical track and the larger count is used: seen side-on, or
  sampled at only ~1-2 Hz, a desk wave (the hand arcing about the elbow)
  shows up mostly as a vertical zig-zag. ``min_reversals`` (default 1, i.e.
  there-and-back) across at least ``min_samples`` raised samples inside
  ``window_s`` seconds triggers - but only once a raised sample AFTER the
  reversal confirms the hand is still up. That confirmation is what keeps a
  hand brought to the mouth and lowered again (drinking: up, hold, back down
  out of the zone) from firing.

Sample-rate agnostic: on the loaded Pi CM4 a pose pass is ~0.4-0.6 s, so the
runtime feeds ~1.5-2.5 samples/s while a hand is up; the defaults still fire
on a real desk wave sampled at ~1 Hz.

Pure + deterministic: no camera, no model, no clock — the caller passes
``t`` (seconds, monotonic). Unit-tested on synthetic keypoint sequences and on
anonymised keypoint numbers dumped from the live camera.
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
L_ELBOW = 7
R_ELBOW = 8
L_WRIST = 9
R_WRIST = 10
NUM_KEYPOINTS = 17

# A keypoint is (x, y, confidence) in image pixels; y grows DOWNWARD.
Keypoint = Sequence[float]

# side -> (wrist, elbow, shoulder)
SIDES: dict[str, tuple[int, int, int]] = {
    "left": (L_WRIST, L_ELBOW, L_SHOULDER),
    "right": (R_WRIST, R_ELBOW, R_SHOULDER),
}


@dataclass(frozen=True)
class WaveParams:
    """Tunables. Defaults suit ~1-2.5 samples/s on the Pi."""

    min_reversals: int = 1       # direction changes needed (1 => 2 swings)
    min_samples: int = 3         # raised samples (of one kind) needed
    window_s: float = 5.0        # all of it must fall inside this window
    min_swing: float = 0.2       # shoulder-widths of travel per counted swing
    min_conf: float = 0.4        # shoulder / nose confidence floor
    wrist_conf: float = 0.25     # wrist confidence floor (blurs while waving)
    elbow_conf: float = 0.3      # elbow confidence floor (wrist fallback)
    # Wrist raised: y < shoulder_y + wrist_tolerance * width (y grows down).
    wrist_tolerance: float = 0.75
    # Elbow raised (wrist unusable): y < shoulder_y + elbow_tolerance * width.
    elbow_tolerance: float = 0.1
    # Confidently lowered (breaks the run): wrist y > shoulder_y + this * width.
    lowered_tolerance: float = 1.0
    min_shoulder_px: float = 8.0  # ignore people too small / side-on to measure
    width_median_n: int = 7      # shoulder width = median of the last N samples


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
        # side -> (t, normalised x, normalised y, kind), kind "wrist" | "elbow"
        self._hist: dict[str, deque[tuple[float, float, float, str]]] = {
            side: deque() for side in SIDES
        }
        self._widths: deque[float] = deque(maxlen=max(1, self.params.width_median_n))
        self._raised: dict[str, bool] = {side: False for side in SIDES}

    # -- state --------------------------------------------------------------
    def reset(self) -> None:
        """Forget all history (after a trigger, or when detection pauses)."""
        for side in SIDES:
            self._hist[side].clear()
            self._raised[side] = False
        self._widths.clear()

    @property
    def hand_raised(self) -> bool:
        """True iff the latest sample had a hand up (see the raised gate).

        The runtime uses this to sample faster ("burst") while a wave may be
        in progress and slowly otherwise, to keep CPU low."""
        return any(self._raised.values())

    # -- core ---------------------------------------------------------------
    @staticmethod
    def _conf_ok(kp: Keypoint, floor: float) -> bool:
        return len(kp) >= 3 and float(kp[2]) >= floor

    def _ok(self, kp: Keypoint) -> bool:
        return self._conf_ok(kp, self.params.min_conf)

    def _clear_raised(self) -> None:
        for side in SIDES:
            self._raised[side] = False

    def classify(self, wrist: Keypoint, elbow: Keypoint, shoulder_y: float,
                 width: float) -> tuple[str, Optional[str], float, float]:
        """One arm -> (state, kind, x, y); state "raised" | "lowered" | "unsure".

        ``kind`` is the keypoint that tracks the hand ("wrist"/"elbow")."""
        p = self.params
        wrist_ok = self._conf_ok(wrist, p.wrist_conf)
        elbow_ok = self._conf_ok(elbow, p.elbow_conf)
        if wrist_ok:
            wy = float(wrist[1])
            forearm_up = (not elbow_ok) or wy <= float(elbow[1])
            if wy < shoulder_y + p.wrist_tolerance * width and forearm_up:
                return "raised", "wrist", float(wrist[0]), wy
            if wy > shoulder_y + p.lowered_tolerance * width:
                if not (elbow_ok and float(elbow[1]) < shoulder_y + p.elbow_tolerance * width):
                    return "lowered", None, 0.0, 0.0
        if elbow_ok and float(elbow[1]) < shoulder_y + p.elbow_tolerance * width:
            # Wrist out of frame / blurred / mislocated, but the arm is up.
            return "raised", "elbow", float(elbow[0]), float(elbow[1])
        return "unsure", None, 0.0, 0.0

    def update(self, keypoints: Optional[Sequence[Keypoint]], t: float) -> bool:
        """Feed one sample. Returns True exactly when a wave is recognised.

        ``keypoints``: 17 ``(x, y, conf)`` triples for the primary person, or
        ``None`` when no person was found (history ages out; not a reset, so a
        single missed frame mid-wave is tolerated).
        """
        p = self.params
        self._expire(t)
        if keypoints is None or len(keypoints) < NUM_KEYPOINTS:
            self._clear_raised()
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
            self._clear_raised()
            return False
        if width < p.min_shoulder_px:
            self._clear_raised()
            return False
        self._widths.append(width)
        width = sorted(self._widths)[len(self._widths) // 2]

        fired = False
        for side, (wi, ei, si) in SIDES.items():
            shoulder = keypoints[si]
            if self._ok(shoulder):
                shoulder_y = float(shoulder[1])
            else:
                # Side-on: use the visible shoulder's height for both arms.
                other = rs if si == L_SHOULDER else ls
                shoulder_y = float(other[1])
            state, kind, x, y = self.classify(keypoints[wi], keypoints[ei],
                                           shoulder_y, width)
            if state == "lowered":
                # Confidently lowered: the wave (if any) is over.
                self._hist[side].clear()
                self._raised[side] = False
                continue
            if state != "raised":
                # Unsure where the hand is: skip, keep the run alive.
                self._raised[side] = False
                continue
            self._raised[side] = True
            self._hist[side].append((t, (x - mid_x) / width,
                                     (y - shoulder_y) / width, kind or "wrist"))
            pts = [(ts, xn, yn) for ts, xn, yn, k in self._hist[side] if k == kind]
            if len(pts) < p.min_samples:
                continue
            # Reversals must be completed BEFORE the latest sample, i.e. the
            # hand is confirmed still up after swinging back. Bringing a glass
            # to the mouth and lowering it reverses once, then leaves the zone.
            body = pts[:-1]
            rx = count_reversals([xn for _t, xn, _y in body], p.min_swing)
            ry = count_reversals([yn for _t, _x, yn in body], p.min_swing)
            if max(rx, ry) >= p.min_reversals:
                log.info("wave detected (%s hand via %s, %d samples over %.1fs, "
                         "reversals x=%d y=%d)", side, kind, len(pts),
                         t - pts[0][0], rx, ry)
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

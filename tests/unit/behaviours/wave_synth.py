"""Synthetic COCO-17 pose sequences for the wave-to-chat tests (issue #48)."""

from __future__ import annotations

import math

# A person facing the camera: shoulders 100 px apart at y=200 (image y down).
L_SHOULDER_XY = (350.0, 200.0)
R_SHOULDER_XY = (250.0, 200.0)


def pose(*, r_wrist=(300.0, 300.0), l_wrist=(350.0, 320.0), conf=0.9,
         wrist_conf=None, shoulder_conf=None):
    """One 17-keypoint set; everything not set is a plausible low-arm pose."""
    kps = [(300.0, 100.0, conf)] * 17
    kps = list(kps)
    sc = conf if shoulder_conf is None else shoulder_conf
    wc = conf if wrist_conf is None else wrist_conf
    kps[5] = (*L_SHOULDER_XY, sc)
    kps[6] = (*R_SHOULDER_XY, sc)
    kps[9] = (*l_wrist, wc)
    kps[10] = (*r_wrist, wc)
    # Elbows: below the shoulders; under a raised wrist (forearm up), else
    # midway down a lowered arm.
    for ei, (wx, wy), sx in ((7, l_wrist, L_SHOULDER_XY[0]), (8, r_wrist, R_SHOULDER_XY[0])):
        ey = 230.0 if wy < 200.0 else (200.0 + wy) / 2.0
        kps[ei] = ((wx + sx) / 2.0, ey, sc)
    return kps


def wave_sequence(*, hz=1.0, fps=4.0, seconds=3.0, amp_px=40.0, raised=True,
                  t0=0.0, centre_x=230.0, wrist_conf=0.9, side="right"):
    """(t, keypoints) samples of a wrist swinging sinusoidally.

    Raised: wrist at y=120 (above the shoulders at 200); else y=300 (below).
    Phase is offset so samples never sit exactly on a zero crossing pattern.
    """
    out = []
    n = int(round(seconds * fps))
    y = 120.0 if raised else 300.0
    for i in range(n):
        t = t0 + i / fps
        x = centre_x + amp_px * math.sin(2 * math.pi * hz * t + 0.7)
        if side == "right":
            out.append((t, pose(r_wrist=(x, y), wrist_conf=wrist_conf)))
        else:
            out.append((t, pose(l_wrist=(x + 140.0, y), wrist_conf=wrist_conf)))
    return out


def static_raised_sequence(*, fps=4.0, seconds=4.0, jitter_px=3.0, t0=0.0):
    """Hand held up, still, with a little keypoint jitter."""
    out = []
    n = int(round(seconds * fps))
    for i in range(n):
        t = t0 + i / fps
        jx = jitter_px if i % 2 else -jitter_px
        out.append((t, pose(r_wrist=(230.0 + jx, 120.0))))
    return out


def feed(detector, seq):
    """Feed a sequence; return the list of sample times that fired."""
    return [t for t, kps in seq if detector.update(kps, t)]

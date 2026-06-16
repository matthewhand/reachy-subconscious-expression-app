"""Guard-mode PANORAMA — angle-stitch recent gallery frames into one wide view.

M104. The guard patrol slowly pans the room, saving a frame at every sweep
position; each gallery sidecar carries the body pan angle (``body_yaw``, radians;
``> 0`` = left, ``< 0`` = right per guard.html's ``angleLabel``), the detector
``detections`` list, and the M99 ``consensus`` verdict. This module reads the
recent gallery entries and assembles them into a single WIDE-ANGLE panorama so
the operator can see the whole watched room at a glance.

Pipeline
--------
1. SELECT one representative frame per pan-angle BUCKET
   (:func:`select_panorama_frames`):
     * Bucket the recent entries by ``body_yaw`` — nearby yaws cluster into one
       bucket (tunable :data:`BUCKET_WIDTH_RAD`), so the natural sweep positions
       (left / center / right — and MORE if the sweep has more distinct yaws,
       e.g. the default 5-position plan ``{0.6, 0.3, 0.0, -0.3, -0.6}``) each
       become a bucket.
     * Within a bucket, DETECTION TAKES PRECEDENCE: prefer the most-recent frame
       that HAS A DETECTION (the M100 :func:`gallery.has_detection` rule —
       non-empty ``detections`` AND ``consensus`` != ``disputed``) within a
       recency window (:data:`RECENCY_WINDOW_S`); only if no detection-bearing
       frame falls in that window do we use the plain most-recent frame for the
       bucket. Each representative records whether it is detection-bearing, which
       drives compositing priority downstream.
     * Order buckets LEFT -> RIGHT by descending ``body_yaw`` (matches a physical
       pan: positive yaw = left edge, negative = right edge).

2. STITCH the ordered representatives into a panorama (:func:`stitch_panorama`):
     * PRIMARY: ``cv2.Stitcher`` (feature-based) over the ordered frames. Used
       only when NO bucket is detection-bearing — the Stitcher reprojects/blends
       freely and we cannot guarantee a detected subject ends up on top, so we
       reserve it for the all-empty case where precedence is moot.
     * FALLBACK / DETECTION PATH: a GEOMETRIC yaw-based horizontal layout. Each
       frame is placed at an x-offset proportional to its ``body_yaw`` delta
       (known pan angle -> known pixel offset via a tunable
       :data:`PX_PER_RAD`), overlaps feathered. DETECTION-BEARING frames are
       composited LAST (on top) so a detected subject is never overwritten by an
       adjacent empty frame's overlap. This path is also used whenever the
       Stitcher returns non-OK, raises, or has < 2 frames.

   Detection precedence is therefore HONOURED structurally: any detection-bearing
   bucket forces the geometric path, where detection frames are drawn last.

3. Encode to bounded JPEG bytes (:func:`stitch_panorama` -> ``cv2.imencode``).

SAFETY
------
  * Read-only over the gallery — never opens a robot connection, never writes.
  * Every failure is swallowed and returns ``None`` so the caller can serve a
    graceful "no panorama yet"; this must never raise into a request handler.
  * Output is bounded: the geometric canvas width is capped
    (:data:`MAX_CANVAS_W`) and frames are downscaled to :data:`FRAME_H` rows so
    a long sweep can't allocate an unbounded image.

Tunables (env-free constants here; the route layer owns the cache TTL). All are
conservative defaults the operator can veto:
  BUCKET_WIDTH_RAD   yaw cluster width (rad) — how close two yaws must be to
                     share a bucket. 0.15 cleanly separates the default plan's
                     0.3-rad-spaced positions.
  RECENCY_WINDOW_S   how far back (s) a detection-bearing frame may be and still
                     beat a newer empty frame in its bucket.
  PX_PER_RAD         geometric layout scale: horizontal pixels per radian of yaw
                     delta. With FRAME_H-tall frames this sets the overlap.
  FRAME_H            frames are resized to this many rows before layout/stitch.
  MAX_CANVAS_W       hard cap on the geometric canvas width (px).
  JPEG_QUALITY       imencode quality for the returned panorama.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from .gallery import has_detection

log = logging.getLogger("guard_panorama")

# -- tunables (see module docstring) ---------------------------------------
BUCKET_WIDTH_RAD = 0.15
RECENCY_WINDOW_S = 120.0
PX_PER_RAD = 640.0
FRAME_H = 180
MAX_CANVAS_W = 4096
JPEG_QUALITY = 80

# How many recent entries to consider when building a panorama. The selector
# only keeps one frame per bucket, but it must see enough history to find a
# detection-bearing frame within a bucket's recency window.
DEFAULT_RECENT_LIMIT = 120


# -- M110 live/dynamic recency fade ----------------------------------------
# Older frames fade toward a brightness floor; the newest frame is full
# brightness. Fade is measured against the NEWEST placed frame's ts (NOT
# wall-clock), so a fixed gallery renders deterministically (the route's
# newest-frame-id cache stays valid) and the fade ADVANCES naturally as the
# sweep saves new frames (new newest -> older frames are relatively older ->
# dimmer). Detection-bearing frames hold a higher floor over a longer window.
FADE_S_DEFAULT = 20.0     # full->floor window (s); <=0 disables fade
FADE_FLOOR = 0.25         # dimmest an empty frame fades to
DET_FADE_FLOOR = 0.6      # detection frames hold brighter
DET_FADE_MULT = 2.0       # detections fade over a longer window


def _fade_s() -> float:
    """Recency-fade window in seconds (env REACHY_GUARD_PANO_FADE_S). <=0 off."""
    try:
        return float(os.environ.get("REACHY_GUARD_PANO_FADE_S", FADE_S_DEFAULT))
    except (TypeError, ValueError):
        return FADE_S_DEFAULT


def _alpha_for(age_s: float, has_det: bool, fade_s: float) -> float:
    """Brightness multiplier for a frame `age_s` older than the newest frame:
    newest (age 0) -> 1.0; linearly to a floor at age>=window. Detection frames
    hold a higher floor over a longer window. fade_s<=0 -> 1.0 (no fade)."""
    if fade_s <= 0:
        return 1.0
    floor = DET_FADE_FLOOR if has_det else FADE_FLOOR
    window = fade_s * (DET_FADE_MULT if has_det else 1.0)
    frac = max(0.0, 1.0 - max(0.0, age_s) / window)
    return floor + (1.0 - floor) * frac


def _ts_of(pf) -> float:
    """A PanoramaFrame's capture ts (from its sidecar meta), 0.0 if absent."""
    try:
        return float(pf.meta.get("ts") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _dim(arr, alpha, np):
    """Scale a BGR array's brightness by alpha (clamped 0..255). ~1 = unchanged."""
    if alpha >= 0.999:
        return arr
    return (arr.astype(np.float32) * float(alpha)).clip(0, 255).astype(np.uint8)


class PanoramaFrame:
    """One bucket's chosen representative, ready for the stitch stage.

    Attributes
    ----------
    eid:            gallery entry id.
    body_yaw:       pan angle (rad) of the representative frame.
    has_det:        whether the frame HAS a detection (drives compositing order).
    meta:           the full sidecar dict (so callers can surface labels etc.).
    """

    __slots__ = ("eid", "body_yaw", "has_det", "meta")

    def __init__(self, eid: str, body_yaw: float, has_det: bool, meta: dict):
        self.eid = eid
        self.body_yaw = body_yaw
        self.has_det = has_det
        self.meta = meta

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (f"PanoramaFrame(eid={self.eid!r}, yaw={self.body_yaw:.3f}, "
                f"det={self.has_det})")


def _yaw_of(meta: dict) -> float | None:
    """Return a frame's ``body_yaw`` as a float, or ``None`` if absent/unusable.

    A frame with no usable pan angle can't be placed in the panorama (we don't
    know where it points), so it is dropped from selection."""
    y = meta.get("body_yaw")
    if y is None:
        return None
    try:
        return float(y)
    except (TypeError, ValueError):
        return None


def select_panorama_frames(
    entries: list[dict],
    *,
    bucket_width: float = BUCKET_WIDTH_RAD,
    recency_window_s: float = RECENCY_WINDOW_S,
) -> list[PanoramaFrame]:
    """Pick ONE representative frame per pan-angle bucket, ordered left->right.

    ``entries`` is the gallery's newest-first list (as from
    :meth:`GuardGallery.list_entries`); each is a sidecar dict carrying at least
    ``id``, ``ts``, ``body_yaw``, ``detections`` and (optionally) ``consensus``.

    BUCKETING — frames are clustered by ``body_yaw``: yaws within ``bucket_width``
    of a cluster's centre join that cluster. The default plan's 5 positions
    (``±0.6, ±0.3, 0``) each become their own bucket; a denser sweep yields more
    buckets. Frames with no usable ``body_yaw`` are dropped (we can't place
    them).

    DETECTION PRIORITY — within a bucket the representative is the most-recent
    frame that HAS A DETECTION (M100 :func:`has_detection`: non-empty detections
    AND consensus != ``disputed``) whose age is within ``recency_window_s`` of the
    bucket's newest frame; if no detection-bearing frame falls in that window, the
    plain most-recent frame for the bucket is used. ``has_det`` is recorded on
    each representative to drive compositing precedence in the stitch stage.

    ORDERING — buckets are returned LEFT -> RIGHT, i.e. DESCENDING ``body_yaw``
    (positive yaw = left, negative = right), matching a physical pan.
    """
    bw = abs(bucket_width) or BUCKET_WIDTH_RAD

    # Keep only placeable frames, paired with a numeric yaw. ``entries`` is
    # newest-first; we preserve that order within each bucket so "most-recent"
    # is just "first seen".
    placeable: list[tuple[float, dict]] = []
    for m in entries:
        if not isinstance(m, dict):
            continue
        y = _yaw_of(m)
        if y is None:
            continue
        placeable.append((y, m))

    if not placeable:
        return []

    # Cluster by yaw. Sort by yaw, then greedily group runs whose neighbours are
    # within ``bw``. Each contiguous run becomes one bucket. (Greedy single-link
    # clustering is plenty for the handful of discrete sweep positions; it keeps
    # the natural plan positions apart while merging jitter around each.)
    by_yaw = sorted(placeable, key=lambda p: p[0])
    buckets: list[list[tuple[float, dict]]] = []
    cur: list[tuple[float, dict]] = [by_yaw[0]]
    for y, m in by_yaw[1:]:
        if y - cur[-1][0] <= bw:
            cur.append((y, m))
        else:
            buckets.append(cur)
            cur = [(y, m)]
    buckets.append(cur)

    reps: list[PanoramaFrame] = []
    for bucket in buckets:
        # Restore newest-first ordering inside the bucket (cluster sorted by yaw).
        members = sorted(bucket, key=lambda p: p[1].get("ts", 0), reverse=True)
        newest_ts = members[0][1].get("ts", 0)

        chosen_y, chosen = members[0]  # default: plain most-recent
        chosen_has_det = has_detection(chosen)

        # Detection precedence within the recency window: scan newest-first for a
        # detection-bearing frame young enough to beat the plain newest.
        for y, m in members:
            if not has_detection(m):
                continue
            age = newest_ts - m.get("ts", 0)
            if age <= recency_window_s:
                chosen_y, chosen, chosen_has_det = y, m, True
            break  # first (newest) detection-bearing frame decides; stop either way

        reps.append(PanoramaFrame(
            eid=str(chosen.get("id", "")),
            body_yaw=chosen_y,
            has_det=chosen_has_det,
            meta=chosen,
        ))

    # Left -> right == descending yaw (positive yaw is the left edge of the pan).
    reps.sort(key=lambda r: r.body_yaw, reverse=True)
    return reps


def _load_bgr(image_bytes: bytes):
    """Decode JPEG bytes to a BGR uint8 array via cv2, or ``None`` on failure."""
    import cv2  # local import — keep module import cheap / mockable
    import numpy as np

    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        return None
    return img


def _resize_to_h(img, target_h: int):
    """Resize ``img`` to ``target_h`` rows, preserving aspect ratio."""
    import cv2

    h, w = img.shape[:2]
    if h == target_h or h == 0:
        return img
    new_w = max(1, int(round(w * (target_h / float(h)))))
    return cv2.resize(img, (new_w, target_h), interpolation=cv2.INTER_AREA)


def _encode_jpeg(img) -> bytes | None:
    """Encode a BGR array to bounded JPEG bytes, or ``None`` on failure."""
    import cv2

    ok, buf = cv2.imencode(
        ".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
    if not ok:
        return None
    return buf.tobytes()


def _geometric_layout(
    frames: list[tuple[PanoramaFrame, Any]],
    *,
    px_per_rad: float = PX_PER_RAD,
    max_canvas_w: int = MAX_CANVAS_W,
):
    """Place each frame at an x-offset from its ``body_yaw`` onto a wide canvas.

    ``frames`` is ``[(PanoramaFrame, bgr_image), ...]`` already ordered
    left->right (descending yaw). Each frame's left edge sits at
    ``(yaw_max - yaw) * px_per_rad`` so larger yaw (left) maps to smaller x.
    Overlaps are FEATHER-blended for empty-over-empty regions; DETECTION-BEARING
    frames are composited LAST (last-wins / on top) so a detected subject is
    never overwritten by an adjacent empty frame's overlap.

    Returns the composited BGR canvas, or ``None`` if nothing was placed.
    """
    import numpy as np

    if not frames:
        return None

    # All frames are FRAME_H tall by now; compute integer x-offsets from yaw.
    yaws = [pf.body_yaw for pf, _ in frames]
    yaw_max = max(yaws)
    placements: list[tuple[PanoramaFrame, Any, int]] = []
    canvas_w = 0
    canvas_h = 0
    for pf, img in frames:
        if img is None:
            continue
        h, w = img.shape[:2]
        x = int(round((yaw_max - pf.body_yaw) * px_per_rad))
        x = max(0, x)
        placements.append((pf, img, x))
        canvas_w = max(canvas_w, x + w)
        canvas_h = max(canvas_h, h)

    if not placements or canvas_w == 0 or canvas_h == 0:
        return None

    canvas_w = min(canvas_w, max_canvas_w)
    canvas = np.zeros((canvas_h, canvas_w, 3), dtype=np.uint8)
    # Coverage accumulator for feather-blending empty-over-empty overlaps.
    covered = np.zeros((canvas_h, canvas_w), dtype=bool)

    # M110 recency fade: dim each frame by age vs the newest placed frame.
    fade_s = _fade_s()
    newest_ts = max((_ts_of(pf) for pf, _, _ in placements), default=0.0)

    # Two passes so detection precedence is structural: EMPTY frames first
    # (feather-blended where they overlap each other), DETECTION frames last
    # (hard last-wins on top so a detected subject is never overwritten).
    empties = [(pf, img, x) for (pf, img, x) in placements if not pf.has_det]
    dets = [(pf, img, x) for (pf, img, x) in placements if pf.has_det]

    for pf, img, x in empties:
        h, w = img.shape[:2]
        x0 = min(x, canvas_w)
        x1 = min(x + w, canvas_w)
        if x1 <= x0:
            continue
        region = canvas[0:h, x0:x1]
        sub = _dim(img[0:h, 0:(x1 - x0)],
                   _alpha_for(newest_ts - _ts_of(pf), False, fade_s), np)
        cov = covered[0:h, x0:x1]
        # Feather: where this frame overlaps already-covered pixels, average;
        # elsewhere paint directly. Average is a cheap symmetric blend that
        # avoids a hard seam in the empty background.
        overlap = cov
        fresh = ~cov
        region[fresh] = sub[fresh]
        if overlap.any():
            blended = ((region[overlap].astype(np.uint16)
                        + sub[overlap].astype(np.uint16)) // 2).astype(np.uint8)
            region[overlap] = blended
        canvas[0:h, x0:x1] = region
        covered[0:h, x0:x1] = True

    for pf, img, x in dets:
        h, w = img.shape[:2]
        x0 = min(x, canvas_w)
        x1 = min(x + w, canvas_w)
        if x1 <= x0:
            continue
        # Detection frame: hard last-wins over its whole footprint (on top),
        # dimmed by its recency alpha (detections hold brightness longer).
        canvas[0:h, x0:x1] = _dim(img[0:h, 0:(x1 - x0)],
                                  _alpha_for(newest_ts - _ts_of(pf), True, fade_s), np)
        covered[0:h, x0:x1] = True

    return canvas


def _try_cv2_stitch(images: list[Any]):
    """Attempt a feature-based cv2 panorama. Returns the stitched BGR array on
    OK, else ``None`` (non-OK status, < 2 images, or any cv2 raise)."""
    import cv2

    if len(images) < 2:
        return None
    try:
        stitcher = cv2.Stitcher_create(cv2.Stitcher_PANORAMA)
        status, pano = stitcher.stitch(images)
        if status == cv2.Stitcher_OK and pano is not None and pano.size > 0:
            return pano
        return None
    except Exception:  # noqa: BLE001 — any stitch failure -> geometric fallback
        log.debug("guard.panorama: cv2 stitch failed (non-fatal)", exc_info=True)
        return None


def stitch_panorama(
    reps: list[PanoramaFrame],
    image_loader,
    *,
    px_per_rad: float = PX_PER_RAD,
    frame_h: int = FRAME_H,
    max_canvas_w: int = MAX_CANVAS_W,
) -> bytes | None:
    """Stitch the selected representatives into a panorama; return JPEG bytes.

    ``reps`` is the left->right ordered output of :func:`select_panorama_frames`.
    ``image_loader(eid) -> bytes | None`` fetches each frame's raw JPEG (the
    route passes ``GuardGallery.read_image``); a frame whose bytes are missing /
    undecodable is skipped.

    STITCH DECISION — detection precedence drives the path:
      * If ANY representative is detection-bearing, use the GEOMETRIC path so the
        detection frame can be composited last (on top). cv2.Stitcher reprojects
        and blends freely and can't guarantee that precedence, so we don't use it
        when a detection must stay on top.
      * Otherwise (all-empty), try ``cv2.Stitcher`` for a true feature-based
        panorama; fall back to the geometric layout if it returns non-OK, raises,
        or has < 2 frames.

    Returns bounded JPEG bytes, or ``None`` if nothing could be assembled
    (no usable frames, decode failures, encode failure). Never raises.
    """
    try:
        if not reps:
            return None

        # Decode + normalise height for every representative we can load.
        loaded: list[tuple[PanoramaFrame, Any]] = []
        for pf in reps:
            raw = None
            try:
                raw = image_loader(pf.eid)
            except Exception:  # noqa: BLE001 — a bad loader call never aborts
                log.debug("guard.panorama: image_loader(%s) raised", pf.eid,
                          exc_info=True)
                raw = None
            if not raw:
                continue
            img = _load_bgr(raw)
            if img is None:
                continue
            loaded.append((pf, _resize_to_h(img, frame_h)))

        if not loaded:
            return None

        any_detection = any(pf.has_det for pf, _ in loaded)

        pano = None
        # M110: cv2.Stitcher reprojects + blends frames into ONE canvas, which
        # destroys per-frame identity, so it cannot express the recency fade
        # (newest bright + on top, older dimmed by age). When the fade is enabled
        # (REACHY_GUARD_PANO_FADE_S > 0, the DEFAULT) we use the GEOMETRIC path so
        # the live/dynamic panorama actually fades; cv2 is reserved for the
        # fade-OFF mode (fade_s <= 0), where a seamless feature-based stitch is
        # preferred. (Detection-bearing reps already force geometric for M104
        # on-top precedence, independent of the fade setting.)
        if not any_detection and _fade_s() <= 0:
            # Fade off: a true feature-based panorama is ideal and precedence is
            # moot. Try cv2 first; geometric fallback on any failure.
            pano = _try_cv2_stitch([img for _, img in loaded])

        if pano is None:
            pano = _geometric_layout(
                loaded, px_per_rad=px_per_rad, max_canvas_w=max_canvas_w)

        if pano is None:
            return None
        return _encode_jpeg(pano)
    except Exception:  # noqa: BLE001 — panorama is best-effort, never load-bearing
        log.debug("guard.panorama: stitch failed (non-fatal)", exc_info=True)
        return None


def build_panorama(
    gallery,
    *,
    recent_limit: int = DEFAULT_RECENT_LIMIT,
    bucket_width: float = BUCKET_WIDTH_RAD,
    recency_window_s: float = RECENCY_WINDOW_S,
    px_per_rad: float = PX_PER_RAD,
) -> bytes | None:
    """End-to-end: read recent gallery entries, select, stitch -> JPEG bytes.

    ``gallery`` is a :class:`GuardGallery` (or anything exposing
    ``list_entries(limit=...)`` and ``read_image(eid)``). Returns the panorama
    JPEG bytes, or ``None`` when there are no usable frames yet (caller serves a
    graceful "no panorama yet"). Best-effort; never raises.
    """
    try:
        entries = gallery.list_entries(limit=recent_limit)
    except Exception:  # noqa: BLE001
        log.debug("guard.panorama: list_entries failed (non-fatal)",
                  exc_info=True)
        return None
    reps = select_panorama_frames(
        entries, bucket_width=bucket_width, recency_window_s=recency_window_s)
    if not reps:
        return None
    return stitch_panorama(
        reps, gallery.read_image, px_per_rad=px_per_rad)


# -- M109 — per-session grouping + per-session stitch -----------------------
# The patrol stamps every gallery sidecar with a ``session`` id (the
# ``GuardGallery.new_session`` ``sess-<int>`` tag); M109 groups frames by it and
# stitches one panorama per session, so the Event Gallery can show a panorama per
# patrol instead of one rolling recent strip. Read-only over the gallery; the
# stitch reuses the exact M104 bucketing + detection-on-top compositing.

# How many recent entries to scan when building the sessions list / a single
# session's panorama. Bounded so a huge gallery can't allocate unboundedly; one
# session is a handful of sweep frames, so a few hundred covers many sessions.
DEFAULT_SESSION_SCAN_LIMIT = 600
# Default cap on how many distinct sessions the sessions-list returns (newest
# first). The UI pages through this; a bound keeps the JSON + DOM small.
DEFAULT_SESSIONS_LIMIT = 60


def _session_of(meta: dict) -> str | None:
    """Return a frame's ``session`` id as a non-empty string, or ``None``.

    A frame with no usable session can't be grouped into a per-session
    panorama, so it is dropped from session grouping (it still appears in the
    flat recent strip / Browse-all)."""
    sid = meta.get("session")
    if sid is None:
        return None
    sid = str(sid).strip()
    return sid or None


def group_entries_by_session(entries: list[dict]) -> list[tuple[str, list[dict]]]:
    """Group ``entries`` by their sidecar ``session`` id, NEWEST SESSION FIRST.

    ``entries`` is the gallery's newest-first list (as from
    :meth:`GuardGallery.list_entries`). Returns ``[(session_id, [members...]),
    ...]`` where the sessions are ordered by their NEWEST member's ``ts``
    (descending) and each session's members preserve the input (newest-first)
    order. Frames with no usable ``session`` id are dropped.
    """
    order: list[str] = []
    groups: dict[str, list[dict]] = {}
    for m in entries:
        if not isinstance(m, dict):
            continue
        sid = _session_of(m)
        if sid is None:
            continue
        if sid not in groups:
            groups[sid] = []
            order.append(sid)
        groups[sid].append(m)
    # Sort sessions by their newest member's ts (entries are newest-first, but a
    # session's frames may be interleaved across the scan window, so compute the
    # max ts per group rather than trusting first-seen order).
    def _newest_ts(sid: str) -> float:
        return max((m.get("ts", 0) or 0) for m in groups[sid])

    order.sort(key=_newest_ts, reverse=True)
    return [(sid, groups[sid]) for sid in order]


def list_sessions(
    gallery,
    *,
    scan_limit: int = DEFAULT_SESSION_SCAN_LIMIT,
    sessions_limit: int = DEFAULT_SESSIONS_LIMIT,
) -> list[dict]:
    """Distinct guard sessions NEWEST-FIRST with per-session frame stats.

    Reads up to ``scan_limit`` recent gallery entries, groups them by
    ``session`` and returns ``[{session, count, latest_ts}, ...]`` newest-first
    (by ``latest_ts``), bounded to ``sessions_limit`` entries. ``count`` is the
    number of scanned frames in that session (within the scan window) and
    ``latest_ts`` is the session's newest frame timestamp. Best-effort: a
    missing / unreadable gallery reads back as an empty list, never raises.
    """
    try:
        entries = gallery.list_entries(limit=scan_limit)
    except Exception:  # noqa: BLE001
        log.debug("guard.panorama: list_entries failed (non-fatal)",
                  exc_info=True)
        return []
    grouped = group_entries_by_session(entries)
    out: list[dict] = []
    for sid, members in grouped[:max(0, sessions_limit)]:
        latest = max((m.get("ts", 0) or 0) for m in members)
        out.append({"session": sid, "count": len(members),
                    "latest_ts": latest})
    return out


def latest_session_id(gallery, *, scan_limit: int = DEFAULT_SESSION_SCAN_LIMIT
                      ) -> str | None:
    """The newest session's id (for the UI's prominent latest panorama), or
    ``None`` when the gallery has no session-tagged frames yet."""
    sessions = list_sessions(gallery, scan_limit=scan_limit, sessions_limit=1)
    return sessions[0]["session"] if sessions else None


def build_panorama_for_session(
    gallery,
    session_id: str,
    *,
    scan_limit: int = DEFAULT_SESSION_SCAN_LIMIT,
    bucket_width: float = BUCKET_WIDTH_RAD,
    recency_window_s: float = RECENCY_WINDOW_S,
    px_per_rad: float = PX_PER_RAD,
) -> bytes | None:
    """Stitch ONE session's frames into a panorama -> JPEG bytes.

    Filters the recent gallery entries to those whose sidecar ``session`` equals
    ``session_id``, then reuses the M104 pipeline verbatim
    (:func:`select_panorama_frames` bucketing + detection-on-top compositing,
    :func:`stitch_panorama`). Returns the panorama JPEG bytes, or ``None`` when
    the session has no usable frames (caller serves a graceful empty-state).
    Best-effort; never raises.
    """
    if not session_id:
        return None
    try:
        entries = gallery.list_entries(limit=scan_limit)
    except Exception:  # noqa: BLE001
        log.debug("guard.panorama: list_entries failed (non-fatal)",
                  exc_info=True)
        return None
    members = [m for m in entries
               if isinstance(m, dict) and _session_of(m) == str(session_id)]
    if not members:
        return None
    reps = select_panorama_frames(
        members, bucket_width=bucket_width, recency_window_s=recency_window_s)
    if not reps:
        return None
    return stitch_panorama(reps, gallery.read_image, px_per_rad=px_per_rad)


def newest_entry_id(entries: list[dict]) -> str | None:
    """Id of the newest entry (entries are newest-first), for cache keying.

    Returns ``None`` for an empty list. Used by the route's brief cache so the
    panorama refreshes when a new frame arrives."""
    for m in entries:
        if isinstance(m, dict) and m.get("id"):
            return str(m["id"])
    return None

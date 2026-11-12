"""One-shot open-vocab look-at: locate a free-text object in a frame.

Used by ``POST /look_at`` via the guardian verb. Perception only — this
module never opens a robot connection and never owns motors.

Pipeline (first hit wins):

  1. Person-like queries (person / face / body / people / human) → the
     existing Haar→YOLO person detector.
  2. YOLO-World open-vocab, if weights are on disk (no implicit download
     on the Pi hot path).
  3. Vision-LLM locate that returns a pixel box, if the deep-pass client
     is configured and enabled.
  4. YOLO-COCO class match when the query is (or aliases to) a COCO label.

A miss is ``None`` — the caller writes a clear ``{ok:false, reason}``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import numpy as np

from .vision import Detection, INTERESTING_LABELS

log = logging.getLogger("guard.look_at")


PERSON_QUERIES = frozenset({
    "person", "people", "face", "body", "human", "someone", "somebody",
    "a person", "a face", "a body",
})

# Free-text → COCO class when World/LLM are dark. Tank is NOT in COCO.
_COCO_ALIASES: dict[str, str] = {
    "human": "person",
    "people": "person",
    "man": "person",
    "woman": "person",
    "cat": "cat",
    "dog": "dog",
    "bird": "bird",
    "car": "car",
    "truck": "truck",
    "bus": "bus",
    "chair": "chair",
    "bottle": "bottle",
    "cup": "cup",
    "laptop": "laptop",
    "phone": "cell phone",
    "cell phone": "cell phone",
    "tv": "tv",
    "book": "book",
}

_YOLO_WORLD_NAME = "yolov8s-worldv2.pt"
_YOLO_WORLD_ENV = "REACHY_YOLO_WORLD_WEIGHTS"
_WORLD_CONF_ENV = "REACHY_LOOK_AT_WORLD_CONF"
# Floor toys are small; 0.15 missed a clearly-visible tank. 0.02 plus a
# minimum box area (below) keeps shelf-specks out.
_WORLD_CONF_DEFAULT = 0.02

_YOLO_WORLD_KNOWN: tuple[Path, ...] = (
    Path(__file__).resolve().parents[2] / _YOLO_WORLD_NAME,
    Path.home() / "reachy-boot" / _YOLO_WORLD_NAME,
    Path.home() / ".cache" / "ultralytics" / _YOLO_WORLD_NAME,
)


@dataclass(frozen=True)
class LocateHit:
    """A bbox for ``query`` in original-frame pixels."""

    label: str
    confidence: float
    bbox: tuple[int, int, int, int]  # x, y, w, h
    source: str
    query: str


def normalize_query(raw: str | None) -> str:
    return " ".join((raw or "").strip().lower().split())


def is_person_query(query: str) -> bool:
    q = normalize_query(query)
    if q in PERSON_QUERIES:
        return True
    # "the person", "a person in a hat"
    return q.split(" ", 1)[-1] in PERSON_QUERIES or q.startswith("person ")


def coco_class_for(query: str) -> str | None:
    q = normalize_query(query)
    if q in INTERESTING_LABELS or q in _COCO_ALIASES.values():
        return q
    return _COCO_ALIASES.get(q)


_MIN_BOX_AREA = int(os.environ.get("REACHY_LOOK_AT_MIN_BOX_AREA", "4000"))


def _best(dets: Sequence[Detection]) -> Detection | None:
    if not dets:
        return None
    kept = [
        d for d in dets
        if (d.bbox[2] or 0) * (d.bbox[3] or 0) >= _MIN_BOX_AREA
    ]
    pool = kept or list(dets)
    return max(
        pool,
        key=lambda d: (
            (d.bbox[2] or 0) * (d.bbox[3] or 0),
            float(d.confidence or 0.0),
        ),
    )


def _hit_from_det(det: Detection, query: str) -> LocateHit:
    return LocateHit(
        label=str(det.label),
        confidence=float(det.confidence),
        bbox=tuple(int(x) for x in det.bbox),  # type: ignore[arg-type]
        source=str(det.source),
        query=query,
    )


def resolve_yolo_world_weights() -> str | None:
    """Absolute path to YOLO-World weights, or None if not on disk.

    Never returns a bare name — we refuse the ultralytics download-on-miss
    path on this Pi (it hangs the motor-owner process).
    """
    env_val = os.environ.get(_YOLO_WORLD_ENV)
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file():
            return str(p.resolve())
        log.warning("look_at: %s=%s is not a file — ignoring", _YOLO_WORLD_ENV, env_val)
    for cand in _YOLO_WORLD_KNOWN:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    return None


def world_available() -> bool:
    return resolve_yolo_world_weights() is not None


def _world_conf() -> float:
    raw = os.environ.get(_WORLD_CONF_ENV)
    try:
        val = float(raw) if raw is not None else _WORLD_CONF_DEFAULT
    except (TypeError, ValueError):
        return _WORLD_CONF_DEFAULT
    return val if val > 0 else _WORLD_CONF_DEFAULT


_world_model = None
_world_failed = False
_world_classes: tuple[str, ...] | None = None
_world_loading = False
_world_lock = None


def _world_sync():
    global _world_lock
    if _world_lock is None:
        import threading
        _world_lock = threading.Lock()
    return _world_lock


def world_ready() -> bool:
    return _world_model is not None and not _world_failed


def world_loading() -> bool:
    return bool(_world_loading) and _world_model is None and not _world_failed


def _vision_budget_allows() -> bool:
    """False when Sleep holds the wakeword RAM stack."""
    try:
        from ..core.feature_budget import VISION, can_load
        return can_load(VISION)
    except Exception:
        return True


def unload_world_model() -> bool:
    """Drop the YOLO-World singleton so Sleep can load wake models.

    Returns True if a model was actually resident. Does not flip
    ``_world_failed`` (a later Active/Guard look-at may retry).
    """
    global _world_model, _world_classes
    with _world_sync():
        model = _world_model
        _world_model = None
        _world_classes = None
    if model is None:
        return False
    del model
    try:
        import gc
        gc.collect()
    except Exception:
        pass
    log.info("look_at: YOLO-World unloaded (wakeword budget)")
    return True


def release_vision() -> None:
    """Drop YOLO-World and the shared person detector."""
    global _shared_detector
    unload_world_model()
    det = _shared_detector
    _shared_detector = None
    if det is not None:
        rel = getattr(det, "release_yolo", None)
        if callable(rel):
            try:
                rel()
            except Exception:
                log.debug("look_at: shared detector release failed", exc_info=True)


def _load_world_model(*, wait: bool = False):
    """Load YOLO-World. Default is kick-off only — never block the caller.

    First ``YOLO()`` on this Pi is tens of seconds and ~3GB. Doing it on the
    guardian request thread wedged e-stop. ``wait=True`` is for a dedicated
    loader thread only. The exclusive lock is NOT held during ``YOLO()`` so
    Sleep can still request an unload; if the budget flipped mid-load the
    fresh model is dropped instead of published.
    """
    global _world_model, _world_failed, _world_loading
    if _world_failed:
        return None
    if _world_model is not None:
        return _world_model
    if not wait:
        if not _vision_budget_allows():
            log.info("look_at: skip YOLO-World load (wakeword holds RAM)")
            return None
        _kick_world_load()
        return None
    # wait=True — kick already reserved _world_loading. Always clear it.
    try:
        if not _vision_budget_allows():
            log.info("look_at: skip YOLO-World load (wakeword holds RAM)")
            return None
        with _world_sync():
            if _world_failed:
                return None
            if _world_model is not None:
                return _world_model
            weights = resolve_yolo_world_weights()
            if not weights:
                _world_failed = True
                log.info("look_at: no YOLO-World weights on disk — open-vocab skip")
                return None
            _world_loading = True
        if not _vision_budget_allows():
            log.info("look_at: skip YOLO-World load (wakeword holds RAM)")
            return None
        from ultralytics import YOLO
        log.info("look_at: loading YOLO-World from %s", weights)
        from ..core.cpu_budget import cap_torch_threads  # issue #56 (C8)
        cap_torch_threads()
        model = YOLO(weights)
        with _world_sync():
            if not _vision_budget_allows():
                log.info(
                    "look_at: YOLO-World loaded then dropped (wakeword budget)"
                )
                del model
                return None
            _world_model = model
            log.info("look_at: YOLO-World ready")
            return _world_model
    except Exception:
        _world_failed = True
        log.warning("look_at: YOLO-World load failed — open-vocab skip",
                    exc_info=True)
        return None
    finally:
        with _world_sync():
            _world_loading = False


def _kick_world_load() -> None:
    global _world_loading
    if not _vision_budget_allows():
        return
    if _world_failed or _world_model is not None:
        return
    import threading
    with _world_sync():
        if _world_failed or _world_model is not None or _world_loading:
            return
        _world_loading = True

    def _run():
        try:
            _load_world_model(wait=True)
        except Exception:
            log.warning("look_at: background YOLO-World load crashed",
                        exc_info=True)

    threading.Thread(target=_run, name="yolo-world-load", daemon=True).start()


def _class_name(names, cls_id: int) -> str:
    """ultralytics ``result.names`` is a dict *or* a list after set_classes()."""
    if isinstance(names, dict):
        return str(names.get(cls_id, cls_id))
    if isinstance(names, (list, tuple)):
        if 0 <= cls_id < len(names):
            return str(names[cls_id])
        return str(cls_id)
    return str(cls_id)


def world_prompts(query: str) -> list[str]:
    """A few surface forms so 'robot tank' still matches a toy tank."""
    q = normalize_query(query)
    out = [q]
    if q.startswith("a "):
        out.append(q[2:])
    if q.startswith("the "):
        out.append(q[4:])
    # Common paraphrases for the tank ask.
    if "tank" in q or "robot" in q:
        for extra in (
            "tank", "toy tank", "robot tank", "remote control tank",
            "toy robot", "toy", "robot",
        ):
            if extra not in out:
                out.append(extra)
    # Dedup, keep order.
    seen: set[str] = set()
    uniq: list[str] = []
    for p in out:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def infer_world(frame_bgr: np.ndarray, query: str) -> list[Detection]:
    """Run YOLO-World for ``query``. Empty list on any failure."""
    global _world_classes
    model = _load_world_model(wait=False)
    if model is None or frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return []
    prompts = world_prompts(query)
    try:
        key = tuple(prompts)
        if _world_classes != key:
            model.set_classes(list(prompts))
            _world_classes = key
        results = model.predict(frame_bgr, verbose=False, conf=_world_conf())
    except Exception:
        log.warning("look_at: YOLO-World infer failed", exc_info=True)
        return []
    out: list[Detection] = []
    for res in results:
        names = getattr(res, "names", {}) or {}
        boxes = getattr(res, "boxes", None)
        if boxes is None:
            continue
        for box in boxes:
            try:
                cls_id = int(box.cls[0])
                label = _class_name(names, cls_id)
                conf = float(box.conf[0])
                x1, y1, x2, y2 = (float(v) for v in box.xyxy[0])
            except Exception:
                continue
            out.append(Detection(
                label=str(label),
                confidence=conf,
                bbox=(
                    int(round(x1)),
                    int(round(y1)),
                    int(round(max(1.0, x2 - x1))),
                    int(round(max(1.0, y2 - y1))),
                ),
                source="yolo",
            ))
    return out


def locate_via_vision_llm(jpeg: bytes, query: str, frame_w: int, frame_h: int) -> LocateHit | None:
    """Ask the configured vision LLM for a pixel box. None if dark / fail."""
    try:
        from . import vision_llm as vl
    except Exception:
        return None
    client = vl.VisionLLMClient(prompt=_locate_prompt(query, frame_w, frame_h))
    if not client.is_configured():
        return None
    verdict = client.verify(jpeg)
    if verdict is None:
        return None
    # Re-parse the raw description for a bbox — verify() only keeps labels.
    # The locate prompt asks for JSON {found, bbox:[x,y,w,h], label}.
    # VisionLLMClient.parse_verdict only understands labels+description, so
    # we also accept a label that looks like "tank@x,y,w,h".
    return _hit_from_verdict(verdict, query, frame_w, frame_h)


def _locate_prompt(query: str, w: int, h: int) -> str:
    return (
        f"Find '{query}' in this {w}x{h} still. Reply with ONLY JSON, no prose: "
        '{"found": true, "label": "<short>", "bbox": [x, y, w, h]} '
        "where bbox is integer pixels (x,y top-left). "
        'If it is not in view: {"found": false, "label": "", "bbox": []}.'
    )


def _hit_from_verdict(verdict, query: str, frame_w: int, frame_h: int) -> LocateHit | None:
    # Prefer a bbox smuggled in description as "x,y,w,h" after a pipe.
    desc = (getattr(verdict, "description", "") or "").strip()
    labels = list(getattr(verdict, "labels", []) or [])
    bbox = _parse_bbox_blob(desc) or _parse_bbox_blob(" ".join(labels))
    if bbox is None:
        return None
    x, y, bw, bh = bbox
    if bw <= 1 or bh <= 1:
        return None
    x = max(0, min(frame_w - 1, x))
    y = max(0, min(frame_h - 1, y))
    label = labels[0] if labels else query
    return LocateHit(
        label=str(label),
        confidence=0.5,
        bbox=(x, y, bw, bh),
        source="vision_llm",
        query=query,
    )


def _parse_bbox_blob(raw: str) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    import json
    import re
    # JSON object with bbox.
    try:
        from .vision_llm import _extract_json_object
        obj = _extract_json_object(raw)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        if obj.get("found") is False:
            return None
        box = obj.get("bbox") or obj.get("box")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            try:
                nums = [int(float(v)) for v in box]
            except (TypeError, ValueError):
                nums = []
            if len(nums) == 4:
                # [x1,y1,x2,y2] vs [x,y,w,h]
                x, y, a, b = nums
                if a > x and b > y and a > 32 and b > 32:
                    return (x, y, a - x, b - y)
                return (x, y, a, b)
    # Loose "x,y,w,h"
    m = re.search(r"(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)", raw)
    if not m:
        return None
    x, y, a, b = (int(m.group(i)) for i in range(1, 5))
    if a > x and b > y and a > 32 and b > 32:
        return (x, y, a - x, b - y)
    return (x, y, a, b)


def locate_in_frame(
    frame_bgr: np.ndarray,
    query: str,
    *,
    detector=None,
    world_infer: Callable[[np.ndarray, str], list[Detection]] | None = infer_world,
    jpeg: bytes | None = None,
    vision_locate: bool = True,
) -> LocateHit | None:
    """Return the best bbox for ``query`` in ``frame_bgr``, or None."""
    q = normalize_query(query)
    if not q:
        return None
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        return None

    if is_person_query(q):
        det = detector if detector is not None else _get_shared_detector()
        try:
            dets = det.detect(frame_bgr, deep_scan=True)
        except Exception:
            log.warning("look_at: person detect failed", exc_info=True)
            dets = []
        people = [
            d for d in (dets or [])
            if str(getattr(d, "label", "") or "").lower()
            in ("person", "face", "body", "people")
        ]
        best = _best(people)
        if best is not None:
            return _hit_from_det(best, q)

    if world_infer is not None:
        try:
            world_hits = world_infer(frame_bgr, q)
        except Exception:
            log.warning("look_at: world infer raised", exc_info=True)
            world_hits = []
        best = _best(world_hits or [])
        if best is not None:
            return _hit_from_det(best, q)

    if vision_locate and jpeg:
        try:
            h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
            hit = locate_via_vision_llm(jpeg, q, w, h)
        except Exception:
            log.debug("look_at: vision-llm locate failed", exc_info=True)
            hit = None
        if hit is not None:
            return hit

    coco = coco_class_for(q)
    if coco and detector is not None:
        try:
            dets = detector.detect(frame_bgr, deep_scan=True)
        except Exception:
            dets = []
        match = [d for d in (dets or []) if str(d.label).lower() == coco]
        best = _best(match)
        if best is not None:
            return _hit_from_det(best, q)

    return None


def encode_jpeg(frame_bgr: np.ndarray) -> bytes | None:
    try:
        import cv2
        ok, buf = cv2.imencode(".jpg", frame_bgr)
        if ok:
            return buf.tobytes()
    except Exception:
        log.debug("look_at: jpeg encode failed", exc_info=True)
    return None


def frame_center(bbox: tuple[int, int, int, int]) -> tuple[float, float]:
    x, y, w, h = bbox
    return float(x) + float(w) / 2.0, float(y) + float(h) / 2.0


def horiz_offset(cx: float, frame_w: int) -> float:
    """-0.5 left edge … +0.5 right edge."""
    fw = float(max(1, frame_w))
    return (float(cx) / fw) - 0.5


# Floor-toy pitch (degrees). Live-measured on this Mini: create_head_pose
# *positive* pitch nods the camera toward the carpet; negative stares at
# the ceiling (the guard "down"=-6 label is the wrong sign for look-at).
SEEK_DOWN_DEG = float(os.environ.get("REACHY_LOOK_AT_SEEK_DOWN_DEG", "16"))
SEEK_YAW_EXTENT = float(os.environ.get("REACHY_LOOK_AT_SEEK_YAW", "0.55"))


def seek_enabled() -> bool:
    """Seek (pan + nod + re-detect) after a current-frame miss. Default ON."""
    raw = os.environ.get("REACHY_LOOK_AT_SEEK", "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


def seek_plan(*, yaw_extent: float | None = None) -> list[dict]:
    """Ordered looks after the current frame misses.

    A still is one cone. The toy tank lives on the floor *somewhere* in the
    room, so we nod down first (we are often staring at the ceiling), then
    sweep body yaw, then a short level pass. Each entry is
    ``{"yaw": rad, "pitch": hint}`` where pitch is ``"level"`` or a degree
    float (negative = down).
    """
    far = float(SEEK_YAW_EXTENT if yaw_extent is None else yaw_extent)
    far = max(0.15, min(0.85, far))
    near = far / 2.0
    down = SEEK_DOWN_DEG
    looks: list[dict] = []
    for yaw in (0.0, near, far, -near, -far):
        looks.append({"yaw": yaw, "pitch": down})
    looks.append({"yaw": far, "pitch": "level"})
    looks.append({"yaw": -far, "pitch": "level"})
    looks.append({"yaw": 0.0, "pitch": "level"})
    return looks


# Shared detector for the person path (lazy).
_shared_detector = None


def _get_shared_detector():
    global _shared_detector
    if _shared_detector is None:
        from .vision import TieredDetector
        _shared_detector = TieredDetector()
    return _shared_detector

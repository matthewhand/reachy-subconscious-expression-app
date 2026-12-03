"""Tiered computer-vision detector for Guard mode (CPU-only Pi).

Two-stage pipeline tuned for a slow patrol on this hardware:

  FAST PASS — OpenCV Haar cascades (face / full-body / cat-face). The frame
  is downscaled (default width 360) for speed and bboxes are scaled back to
  the original resolution. Cheap and always available (cascades ship with
  cv2), but coarse: it only tells us "something humanoid / animal-ish is
  here", not *what* it is.

  DEEP PASS — YOLOv8n (ultralytics, COCO classes). Runs only when the fast
  pass finds a candidate OR a caller-controlled cadence asks for a deep scan
  (so the expensive model isn't paid for on every empty frame). It names the
  object precisely (person + animals: cat/dog/bird/horse/sheep/cow/bear...).

Design constraints:
  - The YOLO model is LAZY-loaded on the first deep pass, and the loader is
    INJECTABLE (constructor arg) so unit tests can run fully offline with a
    fake — the real loader is what initialises yolov8n.pt. The weights path is
    resolved to an EXISTING absolute file first ($REACHY_YOLO_WEIGHTS, then
    known on-disk locations) so we never resolve a bare name against the
    process CWD and trigger ultralytics' download — which hangs on the offline
    Pi; only a genuinely-missing weight falls back to the download path.
  - DEGRADES GRACEFULLY: if YOLO weights can't be loaded (offline / disk
    full / import error) we log a warning ONCE and fall back to Haar-only for
    the rest of the detector's life. detect() never raises on a model
    failure.
  - SAFETY: this module never opens a robot connection and never owns one.
    It is pure perception; the caller passes frames in.

Performance on this Pi (rough, single frame):
  ~0.6 s for the Haar fast pass, ~2.5 s for the YOLO deep pass. Fine for a
  slow patrol cadence; do NOT call this on a hot loop.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Sequence

import cv2
import numpy as np

log = logging.getLogger("guard_vision")


# YOLOv8n weights filename. ultralytics resolves a BARE name relative to the
# process CWD and DOWNLOADS it if absent — which hangs/fails on the offline
# Pi. _resolve_yolo_weights() finds the file on disk first so we hand YOLO()
# an absolute path and never trip the implicit download. See that helper.
_YOLO_WEIGHTS_NAME = "yolov8n.pt"

# Env override (checked first) for the YOLO weights path. Lets an operator
# point at an out-of-tree copy without code changes.
_YOLO_WEIGHTS_ENV = "REACHY_YOLO_WEIGHTS"

# Known on-disk locations to probe (in order) when the env var is unset or its
# target is missing. The first that EXISTS wins. Kept absolute so the result
# is CWD-independent. The reachy-boot host dir is where the weight actually
# lives on this Pi; ~/.cache mirrors ultralytics' own download dir.
_YOLO_WEIGHTS_KNOWN_LOCATIONS: tuple[Path, ...] = (
    # alongside this package's repo root (…/reachy_subconscious_expression_app/
    # guard/vision.py -> repo root is parents[2])
    Path(__file__).resolve().parents[2] / _YOLO_WEIGHTS_NAME,
    # the reachy-boot platform dir (portable: resolved from $HOME)
    Path.home() / "reachy-boot" / _YOLO_WEIGHTS_NAME,
    # ultralytics' default cache location
    Path.home() / ".cache" / "ultralytics" / _YOLO_WEIGHTS_NAME,
    Path.home() / ".cache" / _YOLO_WEIGHTS_NAME,
)


def _resolve_yolo_weights() -> str:
    """Resolve the YOLOv8n weights to an ABSOLUTE path that exists on disk.

    Resolution order:
      1. ``$REACHY_YOLO_WEIGHTS`` if set AND the file exists.
      2. Each entry in ``_YOLO_WEIGHTS_KNOWN_LOCATIONS`` (app repo root, the
         reachy-boot host dir, ~/.cache) — first that exists wins.
      3. Fallback: the bare filename ``yolov8n.pt``.

    The first two branches return a resolved absolute path, so ``YOLO()`` loads
    the existing weights instead of resolving the bare name against the process
    CWD (the guardian runs with CWD=…/reachy-subconscious-expression-app, where
    the file is absent) and trying to DOWNLOAD it — a hang/failure on the
    offline Pi. The bare-name fallback only fires when NO local copy is found;
    it preserves ultralytics' download-on-first-use behaviour for environments
    that actually have network access.
    """
    env_val = os.environ.get(_YOLO_WEIGHTS_ENV)
    if env_val:
        env_path = Path(env_val).expanduser()
        if env_path.is_file():
            return str(env_path.resolve())
        log.warning(
            "guard.vision: %s=%s does not point at a file — ignoring",
            _YOLO_WEIGHTS_ENV,
            env_val,
        )

    for cand in _YOLO_WEIGHTS_KNOWN_LOCATIONS:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:  # pragma: no cover — defensive (e.g. perms on probe)
            continue

    # No local copy found anywhere — return the bare name. ultralytics will try
    # to download it (works online, fails/degrades offline -> Haar-only).
    log.warning(
        "guard.vision: no local %s found (checked %s and known locations); "
        "falling back to bare name — ultralytics may attempt a download",
        _YOLO_WEIGHTS_NAME,
        _YOLO_WEIGHTS_ENV,
    )
    return _YOLO_WEIGHTS_NAME


# Source of a detection: which stage produced it.
Source = Literal["haar", "yolo"]

# COCO classes we care about for Guard mode. Person plus the common animals.
# Anything else YOLO reports is dropped (keeps the spoken summary sane and
# avoids announcing "I see a remote control").
ANIMAL_LABELS = (
    "cat", "dog", "bird", "horse", "sheep", "cow", "bear", "elephant",
    "zebra", "giraffe",
)
INTERESTING_LABELS = ("person",) + ANIMAL_LABELS

# M99 — "quiet" labels. COCO classes that are worth RECORDING (so the gallery
# can scrub back to a parked car / passing truck) but that are NOT, on their
# own, a reason to wake the expensive deep pass or to raise an urgent alert: a
# parked car is background, not an intruder. A frame whose ONLY interesting
# hits are quiet labels is recorded + flagged non-urgent (deferred); a frame
# with ANY non-quiet interesting label (a person, an animal) is a deep-pass
# CANDIDATE. The set is OPERATOR-TUNABLE via REACHY_GUARD_GATE_IGNORE_LABELS
# (comma-separated, e.g. "car,truck"). Default empty so behaviour is unchanged
# until an operator names labels to quiet. Quiet labels are added to the YOLO
# vocabulary so they're kept (recorded) rather than dropped as "uninteresting".
_GATE_IGNORE_ENV = "REACHY_GUARD_GATE_IGNORE_LABELS"

# Env override for the YOLO deep-pass confidence threshold (M99: default ~0.45,
# up from the historical 0.35 so the detector tier is a touch more decisive
# before we spend a deep pass / alert on it). The constructor arg still wins
# when passed explicitly; the env only changes the default.
_YOLO_CONF_ENV = "REACHY_GUARD_YOLO_CONF"
_YOLO_CONF_DEFAULT = 0.45

# Per-label confidence floor (issue #43 leftover). Replaces the hard-coded
# name-list gate with a numeric floor: a detection whose ``confidence`` is
# below this is ignored by the patrol decision. Default 0.0 keeps behaviour
# unchanged; set REACHY_GUARD_MIN_CONF=0.5 to require 50% confidence.
_MIN_CONF_ENV = "REACHY_GUARD_MIN_CONF"
_MIN_CONF_DEFAULT = 0.0


def gate_min_confidence() -> float:
    """Per-label confidence floor for the patrol decision (#43).

    Read fresh from ``REACHY_GUARD_MIN_CONF`` on every call. Default 0.0
    (no floor) so behaviour is unchanged until an operator sets it.
    """
    raw = os.environ.get(_MIN_CONF_ENV)
    if raw is None:
        return _MIN_CONF_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _MIN_CONF_DEFAULT
    return val if val >= 0 else _MIN_CONF_DEFAULT


def meets_confidence(detection: "Detection", floor: "float | None" = None) -> bool:
    """True when ``detection.confidence`` meets the per-label floor (#43)."""
    f = gate_min_confidence() if floor is None else float(floor)
    try:
        return float(getattr(detection, "confidence", 0.0)) >= f
    except (TypeError, ValueError):
        return False


def gate_ignore_labels() -> set[str]:
    """The operator-configured set of 'quiet' labels (lowercased).

    Read fresh from ``REACHY_GUARD_GATE_IGNORE_LABELS`` (comma-separated) on
    every call so a dashboard/env change takes effect on the next sweep without
    a restart. Empty by default."""
    raw = os.environ.get(_GATE_IGNORE_ENV, "")
    return {tok.strip().lower() for tok in raw.split(",") if tok.strip()}


def _default_yolo_conf() -> float:
    """The default YOLO confidence threshold (env-tunable; constructor wins)."""
    raw = os.environ.get(_YOLO_CONF_ENV)
    if raw is None:
        return _YOLO_CONF_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _YOLO_CONF_DEFAULT
    return val if val > 0 else _YOLO_CONF_DEFAULT


def is_quiet(label: str, ignore: "set[str] | None" = None) -> bool:
    """Whether ``label`` is a 'quiet' (deferred, non-urgent) label.

    ``ignore`` defaults to the live :func:`gate_ignore_labels` set."""
    quiet = gate_ignore_labels() if ignore is None else ignore
    return label.lower() in quiet


def is_deep_pass_candidate(
    detections: "Sequence[Detection]", ignore: "set[str] | None" = None
) -> bool:
    """Whether this frame's detections warrant the expensive deep pass / alert.

    True iff at least one detection is NOT a quiet label — i.e. a real subject
    (person, animal, …) is present. A frame whose ONLY hits are quiet labels
    (a parked car) is recorded but deferred: it returns False, so the patrol
    neither spends a deep pass nor raises an urgent alert on it. An empty
    detection list is not a candidate."""
    quiet = gate_ignore_labels() if ignore is None else ignore
    floor = gate_min_confidence()
    return any(
        d.label.lower() not in quiet and meets_confidence(d, floor)
        for d in detections
    )

# Default Haar cascade basenames (resolved against cv2.data.haarcascades).
# Each maps to the coarse label the fast pass emits for a hit.
_DEFAULT_CASCADES: tuple[tuple[str, str], ...] = (
    ("haarcascade_frontalface_default.xml", "face"),
    ("haarcascade_fullbody.xml", "body"),
    ("haarcascade_frontalcatface.xml", "cat"),
)


@dataclass(frozen=True)
class Detection:
    """One detected object.

    bbox is (x, y, w, h) in ORIGINAL-frame pixel coordinates.
    confidence is a 0..1 score (Haar hits get a nominal score since the
    cascade detector has no probability of its own).
    """

    label: str
    confidence: float
    bbox: tuple[int, int, int, int]
    source: Source


# ---------------------------------------------------------------------------
# YOLO loader (real, lazy). Injectable so tests stay offline.
# ---------------------------------------------------------------------------


def _vision_budget_allows() -> bool:
    """False when Sleep holds the wakeword RAM stack."""
    try:
        from ..core.feature_budget import VISION, can_load
        return can_load(VISION)
    except Exception:
        return True


def _default_yolo_loader() -> Callable[[np.ndarray], list[Detection]]:
    """Build and return a YOLOv8n inference callable.

    This is the REAL loader: it imports ultralytics and instantiates the
    model. The weights path is resolved to an existing ABSOLUTE file first
    (via :func:`_resolve_yolo_weights`) so we never depend on the process CWD
    and never trip ultralytics' implicit download on the offline Pi; only when
    no local copy exists does it fall back to the bare name (download path).
    Kept out of ``__init__`` so the import cost is only paid when a deep scan
    is actually requested, and so it can be swapped for a fake in tests.

    The returned callable takes a BGR frame and returns a list[Detection]
    with source='yolo'.
    """
    from ultralytics import YOLO  # heavy import, deferred on purpose

    weights = _resolve_yolo_weights()
    log.info("guard.vision: loading YOLO weights from %s", weights)
    from ..core.cpu_budget import cap_torch_threads  # issue #56 (C8)
    cap_torch_threads()
    model = YOLO(weights)

    def _infer(frame_bgr: np.ndarray) -> list[Detection]:
        results = model(frame_bgr, verbose=False)
        out: list[Detection] = []
        for res in results:
            names = res.names
            boxes = getattr(res, "boxes", None)
            if boxes is None:
                continue
            for box in boxes:
                cls_id = int(box.cls[0])
                label = names.get(cls_id, str(cls_id))
                conf = float(box.conf[0])
                x1, y1, x2, y2 = (float(v) for v in box.xyxy[0])
                bbox = (
                    int(round(x1)),
                    int(round(y1)),
                    int(round(x2 - x1)),
                    int(round(y2 - y1)),
                )
                out.append(
                    Detection(
                        label=label,
                        confidence=conf,
                        bbox=bbox,
                        source="yolo",
                    )
                )
        return out

    return _infer


# ---------------------------------------------------------------------------
# Tiered detector
# ---------------------------------------------------------------------------


class TieredDetector:
    """Haar (fast) -> YOLO (deep) detector with graceful degradation.

    Parameters
    ----------
    yolo_loader:
        Zero-arg callable returning a ``frame_bgr -> list[Detection]``
        inference function. Defaults to the real lazy YOLOv8n loader.
        Injected as a fake in tests so they run offline. Called at most once;
        the result is cached.
    haar_scale_width:
        Width (px) the frame is downscaled to before the Haar pass. Smaller =
        faster, coarser. Bboxes are scaled back to the original frame.
    yolo_min_confidence:
        Drop YOLO detections below this score.
    cascades:
        Iterable of (basename, label) for the Haar pass. Defaults to
        face / fullbody / cat-face shipped with OpenCV.
    """

    def __init__(
        self,
        *,
        yolo_loader: Callable[[], Callable[[np.ndarray], list[Detection]]]
        | None = None,
        haar_scale_width: int = 360,
        yolo_min_confidence: float | None = None,
        cascades: Sequence[tuple[str, str]] | None = None,
    ) -> None:
        self._yolo_loader = yolo_loader or _default_yolo_loader
        self._haar_scale_width = max(1, int(haar_scale_width))
        # M99 — None => the env-tunable default (REACHY_GUARD_YOLO_CONF, ~0.45);
        # an explicit value still wins so tests/ops can pin a threshold.
        self._yolo_min_confidence = (
            _default_yolo_conf() if yolo_min_confidence is None
            else float(yolo_min_confidence)
        )

        # Lazy YOLO state.
        self._yolo_infer: Callable[[np.ndarray], list[Detection]] | None = None
        self._yolo_tried = False  # have we attempted to load yet?
        self._yolo_failed = False  # did the load fail? (then we're Haar-only)

        # Load the Haar cascades eagerly — cheap and always available. A
        # cascade that fails to load is skipped (logged) rather than fatal.
        self._cascades: list[tuple[cv2.CascadeClassifier, str]] = []
        for basename, label in (cascades or _DEFAULT_CASCADES):
            path = basename
            if not _looks_like_path(basename):
                path = cv2.data.haarcascades + basename
            clf = cv2.CascadeClassifier(path)
            if clf.empty():
                log.warning("guard.vision: cascade failed to load: %s", path)
                continue
            self._cascades.append((clf, label))
        if not self._cascades:
            log.warning(
                "guard.vision: no Haar cascades loaded — fast pass disabled"
            )

    # -- public API --------------------------------------------------------

    def detect(
        self, frame_bgr: np.ndarray, *, deep_scan: bool = False
    ) -> list[Detection]:
        """Detect interesting objects in a BGR frame.

        Runs the Haar fast pass first. If it finds any candidate, OR the
        caller passes ``deep_scan=True`` (cadence-driven), the YOLO deep pass
        runs to name objects precisely; results are merged and deduped.

        Never raises on a model failure — a YOLO load/inference error logs a
        warning and falls back to the Haar results.
        """
        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return []

        haar = self._haar_pass(frame_bgr)
        want_deep = deep_scan or bool(haar)
        if not want_deep:
            return haar

        yolo_infer = self._ensure_yolo()
        if yolo_infer is None:
            # Graceful degrade — Haar-only.
            return haar

        try:
            yolo = yolo_infer(frame_bgr)
        except Exception as exc:  # noqa: BLE001 — never let perception crash patrol
            log.warning(
                "guard.vision: YOLO inference failed (%s) — Haar-only", exc
            )
            return haar

        # Keep interesting labels (person + animals) AND any operator-quieted
        # 'quiet' labels (car/truck/…): the quiet ones are RECORDED so the
        # gallery can scrub back to them, but is_deep_pass_candidate() flags a
        # quiet-only frame non-urgent so it never wakes the deep pass / alert.
        # Everything else YOLO reports (a remote control, a chair) is still
        # dropped here so the spoken summary stays sane.
        quiet = gate_ignore_labels()
        keep = set(INTERESTING_LABELS) | quiet
        yolo = [
            d
            for d in yolo
            if d.label.lower() in keep
            and d.confidence >= self._yolo_min_confidence
        ]
        return _merge(haar, yolo)

    def release_yolo(self) -> None:
        """Drop the cached YOLO infer callable so Sleep can load wake models.

        Does not flip ``_yolo_failed`` — a later Active/Guard enter may
        retry. Haar cascades stay (cheap). Safe if never loaded.
        """
        if self._yolo_infer is None:
            self._yolo_tried = False
            return
        self._yolo_infer = None
        self._yolo_tried = False
        try:
            import gc
            gc.collect()
        except Exception:
            pass
        log.info("guard.vision: YOLO weights released (wakeword budget)")

    # -- internals ---------------------------------------------------------

    def _haar_pass(self, frame_bgr: np.ndarray) -> list[Detection]:
        """Run the downscaled Haar cascades; bboxes scaled back to original."""
        if not self._cascades:
            return []

        h, w = frame_bgr.shape[:2]
        if w > self._haar_scale_width:
            scale = self._haar_scale_width / float(w)
            small = cv2.resize(
                frame_bgr,
                (self._haar_scale_width, max(1, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            scale = 1.0
            small = frame_bgr

        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        inv = 1.0 / scale  # to map small-frame coords back to original

        out: list[Detection] = []
        for clf, label in self._cascades:
            try:
                rects = clf.detectMultiScale(
                    gray, scaleFactor=1.1, minNeighbors=4, minSize=(20, 20)
                )
            except cv2.error as exc:
                log.warning(
                    "guard.vision: cascade '%s' detect error: %s", label, exc
                )
                continue
            for (x, y, bw, bh) in rects:
                bbox = (
                    int(round(x * inv)),
                    int(round(y * inv)),
                    int(round(bw * inv)),
                    int(round(bh * inv)),
                )
                out.append(
                    Detection(
                        label=label,
                        confidence=0.5,  # nominal — Haar has no real score
                        bbox=bbox,
                        source="haar",
                    )
                )
        return out

    def _ensure_yolo(
        self,
    ) -> Callable[[np.ndarray], list[Detection]] | None:
        """Lazily load the YOLO inference callable; cache success/failure.

        Returns None if loading has failed (now or previously), which is the
        signal for the caller to fall back to Haar-only.
        """
        if self._yolo_infer is not None:
            return self._yolo_infer
        if self._yolo_failed:
            return None
        if not _vision_budget_allows():
            log.info("guard.vision: skip YOLO load (wakeword holds RAM)")
            return None
        if self._yolo_tried and self._yolo_infer is None:
            # Tried, got None back without raising — treat as unavailable.
            return None

        self._yolo_tried = True
        try:
            self._yolo_infer = self._yolo_loader()
        except Exception as exc:  # noqa: BLE001 — offline / disk full / import
            self._yolo_failed = True
            log.warning(
                "guard.vision: YOLO unavailable (%s) — running Haar-only", exc
            )
            return None
        return self._yolo_infer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _looks_like_path(name: str) -> bool:
    return "/" in name or "\\" in name


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    """Intersection-over-union of two (x, y, w, h) boxes."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ax2, ay2 = ax + aw, ay + ah
    bx2, by2 = bx + bw, by + bh
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter == 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _merge(
    haar: list[Detection],
    yolo: list[Detection],
    *,
    iou_threshold: float = 0.3,
) -> list[Detection]:
    """Merge Haar + YOLO detections, preferring the precise YOLO label.

    YOLO names objects precisely, so every YOLO detection is kept. A coarse
    Haar hit that overlaps any YOLO box (IoU >= threshold) is dropped as a
    duplicate of the better-named YOLO detection. Haar hits with no YOLO
    overlap are kept (something the deep pass missed is still worth knowing).
    """
    merged: list[Detection] = list(yolo)
    for h in haar:
        if any(_iou(h.bbox, y.bbox) >= iou_threshold for y in yolo):
            # special case: keep haar 'face' even if overlaps yolo 'person' so vertical face pitch vector can be shown
            if getattr(h, 'label', '').lower() == 'face':
                merged.append(h)
            continue
        merged.append(h)
    return merged


def summarise(detections: Sequence[Detection]) -> str:
    """Summarise detections into a short spoken phrase.

    Examples
    --------
    []                      -> "I don't see anyone."
    [person]                -> "I see a person."
    [person, dog]           -> "I see a person and a dog."
    [person, person, dog]   -> "I see two people and a dog."

    Coarse Haar-only labels are humanised: face/body -> "person", cat -> "cat".
    Counts are aggregated per label and ordered with people first.
    """
    if not detections:
        return "I don't see anyone."

    counts: dict[str, int] = {}
    for d in detections:
        label = _spoken_label(d.label)
        counts[label] = counts.get(label, 0) + 1

    # People first, then everything else alphabetically — stable, readable.
    def _order(item: tuple[str, int]) -> tuple[int, str]:
        label, _ = item
        return (0 if label == "person" else 1, label)

    parts = [
        _count_phrase(label, n) for label, n in sorted(counts.items(), key=_order)
    ]
    return "I see " + _join_with_and(parts) + "."


def _spoken_label(raw: str) -> str:
    """Map a detector label to a spoken noun."""
    if raw in ("face", "body", "person"):
        return "person"
    return raw


# Irregular plurals we might actually say.
_PLURALS = {"person": "people"}


def _count_phrase(label: str, n: int) -> str:
    if n == 1:
        article = "an" if label[:1].lower() in "aeiou" else "a"
        return f"{article} {label}"
    plural = _PLURALS.get(label, label + "s")
    return f"{_number_word(n)} {plural}"


def _number_word(n: int) -> str:
    words = {
        2: "two", 3: "three", 4: "four", 5: "five",
        6: "six", 7: "seven", 8: "eight", 9: "nine",
    }
    return words.get(n, str(n))


def _join_with_and(parts: list[str]) -> str:
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return ", ".join(parts[:-1]) + f", and {parts[-1]}"

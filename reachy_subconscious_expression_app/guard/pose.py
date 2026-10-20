"""Lightweight human-pose pass for wave-to-chat (issue #48).

Wraps ultralytics ``yolov8n-pose`` (same ultralytics stack as the guard's
``yolov8n``) and returns the COCO-17 keypoints of the PRIMARY person (largest
box) in a BGR frame. Inference runs at ``imgsz`` 256 (``$REACHY_POSE_IMGSZ`` or the
``pose_imgsz`` user setting, both re-read at runtime — issue #82). Statue
defaults 256 px so idle pose is cheaper; raise it live if a wave is missed.

* Weights resolve to an existing local file only — ``$REACHY_POSE_WEIGHTS``,
  then the repo root, ``~/reachy-boot``, ``~/.cache/ultralytics``. There is NO
  bare-name fallback: ultralytics would otherwise try a download at runtime.
  Missing weights => estimator unavailable (logged once), wave-to-chat inert.
* Honours the RAM ``feature_budget``: refuses to load while Sleep holds the
  wake-word stack. :func:`release_pose_model` drops the weights on Sleep. The
  one exception is Statue (issue #48): the guardian calls
  :func:`set_wakeword_coexist` so this small model (yolov8n-pose) may run alongside
  the wake-word detectors while it waits for a wave OR a wake-word.
* The model loader is injectable so tests never import torch/ultralytics.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("guard_pose")

POSE_WEIGHTS_NAME = "yolov8n-pose.pt"
POSE_WEIGHTS_ENV = "REACHY_POSE_WEIGHTS"
POSE_IMGSZ_ENV = "REACHY_POSE_IMGSZ"
DEFAULT_IMGSZ = 256  # Statue / idle default (issue #82)


def _clamp_imgsz(v: int) -> int:
    """Nearest multiple of 32 in 128..640."""
    v = max(128, min(640, int(v)))
    snapped = int(round(v / 32.0) * 32)
    return max(128, min(640, snapped))


def configured_imgsz() -> int:
    """User setting, then ``$REACHY_POSE_IMGSZ``, then the Statue default.

    Re-read every call (issue #82) so a live settings write takes effect
    without restarting. Values snap to a multiple of 32 in 128..640.
    """
    try:
        from ..core import user_settings
        v = user_settings.get("pose_imgsz")
        if v is not None:
            return _clamp_imgsz(int(v))
    except Exception:
        pass
    raw = os.environ.get(POSE_IMGSZ_ENV, "").strip()
    if raw:
        try:
            v = int(raw)
        except ValueError:
            v = 0
        if 128 <= v <= 640:
            return _clamp_imgsz(v)
        log.warning("guard.pose: ignoring %s=%r (want 128..640)",
                    POSE_IMGSZ_ENV, raw)
    return DEFAULT_IMGSZ

_KNOWN_LOCATIONS: tuple[Path, ...] = (
    Path(__file__).resolve().parents[2] / POSE_WEIGHTS_NAME,
    Path.home() / "reachy-boot" / POSE_WEIGHTS_NAME,
    Path.home() / ".cache" / "ultralytics" / POSE_WEIGHTS_NAME,
)

Keypoints = list[tuple[float, float, float]]


def resolve_pose_weights() -> Optional[str]:
    """Absolute path to existing pose weights, or None (never a bare name)."""
    env_val = os.environ.get(POSE_WEIGHTS_ENV)
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file():
            return str(p.resolve())
        log.warning("guard.pose: %s=%s is not a file — ignoring", POSE_WEIGHTS_ENV, env_val)
    for cand in _KNOWN_LOCATIONS:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:  # pragma: no cover — defensive
            continue
    return None


# Statue (issue #48) waits for a wave or a wake-word, so the small pose model
# is allowed to coexist with the wake-word stack while the guardian sets this.
_wakeword_coexist = False


def set_wakeword_coexist(allowed: bool) -> None:
    """Let the pose model load/run while the wake-word stack holds the budget
    (Statue). Cleared when the guardian leaves Statue."""
    global _wakeword_coexist
    _wakeword_coexist = bool(allowed)


def _budget_allows() -> bool:
    if _wakeword_coexist:
        return True
    try:
        from ..core.feature_budget import VISION, can_load
        return can_load(VISION)
    except Exception:
        return True


def _default_loader(weights: str, imgsz: int) -> Callable:
    """Build ``frame -> Keypoints | None`` backed by ultralytics."""
    from ultralytics import YOLO  # heavy, deferred

    log.info("guard.pose: loading pose weights from %s (imgsz=%d)", weights, imgsz)
    # Issue #56 (C8): torch defaults to every core; leave room for STT.
    from ..core.cpu_budget import cap_torch_threads
    cap_torch_threads()
    model = YOLO(weights)

    def _infer(frame) -> Optional[Keypoints]:
        # Re-read at runtime (issue #82) so a settings write applies
        # without reloading the weights.
        try:
            size = configured_imgsz()
        except Exception:
            size = imgsz
        res = model(frame, imgsz=size, verbose=False)
        if not res:
            return None
        r = res[0]
        kps = getattr(r, "keypoints", None)
        boxes = getattr(r, "boxes", None)
        if kps is None or kps.data is None or len(kps.data) == 0:
            return None
        data = kps.data.cpu().numpy()  # (n, 17, 3): x, y, conf
        best = 0
        if boxes is not None and len(boxes) == len(data):
            wh = boxes.xywh.cpu().numpy()[:, 2:4]
            best = int((wh[:, 0] * wh[:, 1]).argmax())
        return [(float(x), float(y), float(c)) for x, y, c in data[best]]

    return _infer


class PoseEstimator:
    """Lazy, thread-safe primary-person pose estimator."""

    def __init__(self, loader: Optional[Callable[[str, int], Callable]] = None,
                 weights_resolver: Callable[[], Optional[str]] = resolve_pose_weights,
                 imgsz: Optional[int] = None) -> None:
        self._loader = loader or _default_loader
        self._resolve = weights_resolver
        self._imgsz = configured_imgsz() if imgsz is None else int(imgsz)
        self._infer: Optional[Callable] = None
        self._lock = threading.Lock()
        self._unavailable_logged = False
        self._failed = False

    @property
    def loaded(self) -> bool:
        return self._infer is not None

    def _ensure(self) -> bool:
        if self._infer is not None:
            return True
        if self._failed or not _budget_allows():
            return False
        with self._lock:
            if self._infer is not None:
                return True
            weights = self._resolve()
            if weights is None:
                if not self._unavailable_logged:
                    log.warning("guard.pose: no %s found (set %s or place it in "
                                "~/reachy-boot) — wave-to-chat inert",
                                POSE_WEIGHTS_NAME, POSE_WEIGHTS_ENV)
                    self._unavailable_logged = True
                return False
            try:
                self._infer = self._loader(weights, self._imgsz)
            except Exception:
                log.exception("guard.pose: loading %s failed — wave-to-chat inert", weights)
                self._failed = True
                return False
        return True

    def primary_keypoints(self, frame) -> Optional[Keypoints]:
        """COCO-17 ``(x, y, conf)`` of the largest person, or None."""
        if frame is None or not self._ensure():
            return None
        try:
            return self._infer(frame)  # type: ignore[misc]
        except Exception:
            log.debug("guard.pose: inference failed (non-fatal)", exc_info=True)
            return None

    def release(self) -> None:
        """Drop the model (Sleep reclaims RAM for the wake-word stack)."""
        with self._lock:
            if self._infer is not None:
                log.info("guard.pose: releasing pose model")
            self._infer = None


_shared: Optional[PoseEstimator] = None
_shared_lock = threading.Lock()


def shared_estimator() -> PoseEstimator:
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = PoseEstimator()
        return _shared


def release_pose_model() -> None:
    """Release the shared estimator's weights, if any were loaded."""
    est = _shared
    if est is not None:
        est.release()

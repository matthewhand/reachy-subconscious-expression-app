"""Guard-mode photo gallery — tmpfs-backed, detection-aware retention.

Every frame the patrol captures is persisted here as an ``<id>.jpg`` image
plus an ``<id>.json`` sidecar of metadata (timestamp, look position,
detections) so the WebUI can offer a *gallery view* to scrub back through what
the robot saw. The live ``/guard/stream`` only ever holds the single latest
frame; this is the durable record across a whole patrol.

Storage lives under a **tmpfs** root (``/tmp`` by default — RAM-backed on this
Pi, so ZERO SD-card wear, matching the operator's "don't wear out the disk"
constraint). The trade-off is volatility: the gallery is cleared on reboot,
which is fine for a session you scrub back through live or shortly after.

Retention (M100) — DETECTION-AWARE
----------------------------------
Because tmpfs spends RAM, retention is bounded and self-pruning, but it is
**biased to keep frames that captured something** and to rotate empty frames
out as age/space demand. Every sweep runs the same priority (cheapest checks
first):

  * NEVER delete a **pinned** frame, or a **not-yet-analyzed** frame (one the
    detector/LLM hasn't ruled on yet — no analysis verdict in the sidecar).
    These two classes are exempt from EVERY pass below; if a budget can only be
    met by deleting them, we log a warning and stop rather than delete them.
  * AGE pass — delete **no-detection** frames older than ``max_age_days``
    (env ``REACHY_GUARD_GALLERY_MAX_AGE_DAYS``, default 7; ``<= 0`` disables).
    Detected + pinned + not-yet-analyzed frames are exempt.
  * DISK pass — when the gallery dir exceeds ``max_dir_gb``
    (env ``REACHY_GUARD_GALLERY_MAX_GB``, default ~= the legacy 100 MiB byte
    cap expressed in GiB), evict OLDEST-FIRST but **no-detection frames go
    first**; detected frames are evicted only if still over budget once every
    evictable no-detection frame is gone. Pinned + not-yet-analyzed are never
    evicted.
  * COUNT cap — the legacy ``MAX_ITEMS`` count cap survives as a backstop, but
    it too is detection-aware: drop no-detection before detected, oldest-first
    within each group, never pinned / not-yet-analyzed.

Net effect: confirmed-object frames are retained; empty frames rotate out.

HAS-DETECTION rule
------------------
A frame **HAS a detection** iff its sidecar ``detections`` is non-empty AND its
``consensus`` is NOT ``disputed``. So:

  * ``verified`` / ``preliminary`` with >= 1 detection -> HAS detection (keep).
  * ``disputed`` (the deep-pass LLM denied the detector) -> NO detection: the
    detector's box was overruled, so the frame is treated as evictable.
  * empty ``detections`` -> NO detection.

NOT-YET-ANALYZED
----------------
A frame is *analyzed* once the detector (and optionally the LLM) has ruled on
it: the sidecar carries an explicit ``analyzed`` flag (set by
:meth:`mark_analyzed`, :meth:`annotate`, :meth:`annotate_consensus`), OR — for
backward compatibility with pre-M100 sidecars — it carries a ``consensus``
field or a non-empty ``detections`` list. A freshly :meth:`save`'d frame is
NOT yet analyzed and is exempt from every prune pass until its verdict lands.

SAFETY
------
  * Pure I/O helper — it NEVER opens a robot connection and never owns one.
  * Every public method is best-effort and MUST NOT raise into the patrol
    loop: a full tmpfs, a race, a malformed sidecar etc. are logged at debug
    and swallowed. Capture must never crash guard mode.
  * ``read_image`` is path-traversal-safe: the id is validated against a strict
    pattern AND the resolved path is confirmed to sit inside the gallery root,
    so a hostile ``id`` from the WebUI can't escape the directory.

Env
---
  REACHY_GUARD_GALLERY_DIR           gallery root (default /tmp/reachy-guard-gallery)
  REACHY_GUARD_GALLERY_MAX_ITEMS     image-count cap backstop (default 300)
  REACHY_GUARD_GALLERY_MAX_BYTES     total-bytes cap (default 100 MiB)
  REACHY_GUARD_GALLERY_MAX_AGE_DAYS  age-pass cutoff in days (default 7; <=0 off)
  REACHY_GUARD_GALLERY_MAX_GB        disk-pass cap in GiB (default ~= MAX_BYTES)
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

log = logging.getLogger("guard_gallery")

GALLERY_DIR_DEFAULT = Path("/tmp/reachy-guard-gallery")
MAX_ITEMS_DEFAULT = 300
MAX_BYTES_DEFAULT = 100 * 1024 * 1024  # 100 MiB of RAM-backed tmpfs

# M100 — age + disk knobs.
#   MAX_AGE_DAYS: no-detection frames older than this are deleted on each sweep.
#                 7 days keeps a week of quiet background by default; <= 0 off.
#   MAX_GB:       disk-pass ceiling, in GiB. Defaults to the legacy MAX_BYTES
#                 (100 MiB) expressed in GiB so behaviour is unchanged unless an
#                 operator opts into a bigger RAM budget — a conservative
#                 default on a RAM-backed tmpfs where every byte is live memory.
MAX_AGE_DAYS_DEFAULT = 7
MAX_GB_DEFAULT = MAX_BYTES_DEFAULT / (1024 ** 3)  # ~0.0977 GiB

_SECONDS_PER_DAY = 86400.0
_BYTES_PER_GB = 1024 ** 3

# A gallery entry id is ``<ms>-<seq>``: zero-padded epoch-millis of capture and
# a 4-digit per-process sequence. Lexicographic order == capture order, and the
# strict shape is what read_image() validates before touching the filesystem.
_ID_RE = re.compile(r"\A\d{13}-\d{4}\Z")


# M99 — consensus between the fast DETECTOR tier (YOLO/Haar) and the optional
# deep-pass LLM-vision verdict. Stored additively in each sidecar's
# ``consensus`` field; the gallery/UI reads it to decide how to surface a frame.
#
#   "preliminary" — a detector hit with NO LLM verdict yet (or the deep-pass
#                   endpoint is unconfigured/disabled). This is the DEFAULT for
#                   any annotated frame until/unless a deep pass runs.
#   "verified"    — detector AND LLM agree on >= 1 label. High confidence.
#   "disputed"    — the LLM ran and DENIES the detector: no label overlap. The
#                   UI hides these unless a 'show unconfirmed' flag is set.
CONSENSUS_PRELIMINARY = "preliminary"
CONSENSUS_VERIFIED = "verified"
CONSENSUS_DISPUTED = "disputed"


def compute_consensus(yolo_labels, llm_labels) -> str:
    """Classify the agreement between the detector and the LLM verdict.

    * ``llm_labels is None`` -> ``preliminary`` (no deep pass ran).
    * any shared label (case-insensitive) -> ``verified``.
    * the LLM ran but shares no label with the detector -> ``disputed``.

    An empty detector label set with a non-None LLM verdict is ``disputed``
    (nothing to corroborate); an empty LLM verdict (the LLM saw nothing the
    detector flagged) is likewise ``disputed``."""
    if llm_labels is None:
        return CONSENSUS_PRELIMINARY
    yolo_set = {str(s).lower() for s in (yolo_labels or [])}
    llm_set = {str(s).lower() for s in (llm_labels or [])}
    return CONSENSUS_VERIFIED if (yolo_set & llm_set) else CONSENSUS_DISPUTED


def has_detection(meta: dict) -> bool:
    """M100 — the canonical HAS-DETECTION rule for a sidecar dict.

    A frame HAS a detection iff its ``detections`` list is non-empty AND its
    ``consensus`` is NOT ``disputed``. ``verified`` / ``preliminary`` (and
    pre-M99 sidecars with no ``consensus`` field at all) with >= 1 detection
    count as keep-worthy; ``disputed`` (the deep-pass LLM overruled the
    detector) is treated as NO detection — i.e. evictable like an empty frame.
    """
    if not isinstance(meta, dict):
        return False
    if meta.get("consensus") == CONSENSUS_DISPUTED:
        return False
    return bool(meta.get("detections"))


# Outbound notify floor. Detector retention still uses ``has_detection`` (a
# 0.46 YOLO box is worth keeping in the gallery); Slack/FTP must not fire on
# that. Env-tunable; default sits well above the YOLO detect floor (0.45).
_NOTIFY_MIN_CONF_ENV = "REACHY_GUARD_NOTIFY_MIN_CONF"
_NOTIFY_MIN_CONF_DEFAULT = 0.70

# Indoor sentry labels that may page Slack/FTP. Animals and clutter stay in
# the gallery but do not notify. Env REACHY_GUARD_NOTIFY_LABELS (comma-separated)
# replaces the default when set.
_NOTIFY_LABELS_ENV = "REACHY_GUARD_NOTIFY_LABELS"
DEFAULT_NOTIFY_LABELS: frozenset[str] = frozenset({
    "person", "face", "body", "people",
    "holding_weapon", "weapon", "multiple_people",
})


def notify_min_confidence() -> float:
    """Minimum detector confidence required to emit a detection notification.

    Read fresh from ``REACHY_GUARD_NOTIFY_MIN_CONF`` so a live env change
    applies on the next feed tick. Invalid / non-positive values fall back to
    ``0.70``. This is independent of the YOLO detect threshold: a low-conf
    box is still recorded; it just does not page Slack."""
    raw = os.environ.get(_NOTIFY_MIN_CONF_ENV)
    if raw is None:
        return _NOTIFY_MIN_CONF_DEFAULT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _NOTIFY_MIN_CONF_DEFAULT
    return val if val > 0 else _NOTIFY_MIN_CONF_DEFAULT


def notify_labels() -> set[str]:
    """Labels that are allowed to emit a detection notification."""
    raw = os.environ.get(_NOTIFY_LABELS_ENV, "")
    toks = {tok.strip().lower() for tok in raw.split(",") if tok.strip()}
    return toks or set(DEFAULT_NOTIFY_LABELS)


def _meta_labels(meta: dict) -> set[str]:
    """Label set on a sidecar or a detection-feed event."""
    out: set[str] = set()
    if not isinstance(meta, dict):
        return out
    for d in (meta.get("detections") or []):
        if isinstance(d, dict) and d.get("label"):
            out.add(str(d["label"]).strip().lower())
        elif d:
            out.add(str(d).strip().lower())
    for lab in (meta.get("labels") or []):
        if lab:
            out.add(str(lab).strip().lower())
    return {x for x in out if x}


def _detection_confidences(meta: dict) -> list[float]:
    """Numeric confidences on a sidecar or a detection-feed event dict."""
    out: list[float] = []
    if not isinstance(meta, dict):
        return out
    for d in (meta.get("detections") or []):
        if isinstance(d, dict) and isinstance(d.get("confidence"), (int, float)):
            out.append(float(d["confidence"]))
    for key in ("confidence", "max_confidence"):
        extra = meta.get(key)
        if isinstance(extra, (int, float)):
            out.append(float(extra))
    return out


def is_notify_worthy(
    meta: dict,
    *,
    min_conf: float | None = None,
    require_verified: bool = False,
) -> bool:
    """Whether a detection-bearing frame is strong enough to notify.

    * Must first pass :func:`has_detection` (non-empty, not ``disputed``).
    * ``verified`` consensus (detector AND LLM agree) is always notify-worthy
      — the deep pass already corroborated the label.
    * When ``require_verified`` is true (the vision LLM is configured),
      anything that is not ``verified`` is held back: preliminary YOLO-only
      hits wait for the second opinion.
    * Only indoor-sentry labels notify (person / weapon / a group). A
      dog or other outdoor class is kept in the gallery but never pages.
    * Otherwise the strongest numeric confidence must meet
      :func:`notify_min_confidence` (default 0.70). Missing confidence is
      treated as 0 (fail closed): a 0.459 YOLO-only box must not Slack.
    """
    if not has_detection(meta):
        return False
    if not (_meta_labels(meta) & notify_labels()):
        return False
    if meta.get("consensus") == CONSENSUS_VERIFIED:
        return True
    if require_verified:
        return False
    floor = notify_min_confidence() if min_conf is None else float(min_conf)
    confs = _detection_confidences(meta)
    return bool(confs) and max(confs) >= floor


def is_analyzed(meta: dict) -> bool:
    """M100 — whether the detector/LLM has ruled on this frame yet.

    True once an analysis verdict exists in the sidecar. The explicit
    ``analyzed`` flag (set by :meth:`mark_analyzed` / :meth:`annotate` /
    :meth:`annotate_consensus`) is authoritative; for backward compatibility a
    sidecar that predates the flag counts as analyzed if it carries a
    ``consensus`` field or a non-empty ``detections`` list. A freshly saved
    frame (no flag, no consensus, empty detections) is NOT yet analyzed and is
    exempt from every prune pass until its verdict lands."""
    if not isinstance(meta, dict):
        return False
    if meta.get("analyzed"):
        return True
    return bool(meta.get("consensus")) or bool(meta.get("detections"))


def default_gallery_dir() -> Path:
    """Resolve the gallery root from the env, falling back to the tmpfs default.

    Shared by the writer (guardian) and the reader (WebUI, a separate process)
    so both agree on the directory without an in-process singleton.
    """
    return Path(os.environ.get("REACHY_GUARD_GALLERY_DIR", str(GALLERY_DIR_DEFAULT)))


def _env_int(name: str, default: int) -> int:
    """Read a positive int from the env; fall back on missing/malformed."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except (TypeError, ValueError):
        log.warning("guard.gallery: %s=%r is not a positive int — using %d",
                    name, raw, default)
        return default


def _env_age_days(name: str, default: int) -> int:
    """Read an int >= 0 from the env (0 / negative DISABLES the age pass).

    Unlike :func:`_env_int` a non-positive value is meaningful here (it turns
    the age pass off), so it is honoured rather than coerced to the default;
    only a missing / malformed value falls back."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        log.warning("guard.gallery: %s=%r is not an int — using %d",
                    name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    """Read a positive float from the env; fall back on missing/malformed."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except (TypeError, ValueError):
        log.warning("guard.gallery: %s=%r is not a positive float — using %g",
                    name, raw, default)
        return default


class GuardGallery:
    """A bounded, tmpfs-backed store of captured patrol frames + metadata.

    Parameters
    ----------
    root:
        Gallery directory. Defaults to :func:`default_gallery_dir`. Created
        lazily on first write.
    max_items / max_bytes:
        Retention ceilings. Default to the ``REACHY_GUARD_GALLERY_MAX_*`` env
        vars, then the module constants. Pruning is detection-aware: it evicts
        no-detection frames before detected ones, oldest-first within each
        group, and never touches pinned or not-yet-analyzed frames.
    max_age_days:
        AGE-pass cutoff (days). No-detection frames older than this are deleted
        each sweep. ``<= 0`` disables the age pass. Defaults to
        ``REACHY_GUARD_GALLERY_MAX_AGE_DAYS`` then :data:`MAX_AGE_DAYS_DEFAULT`.
    max_dir_gb:
        DISK-pass ceiling (GiB). When the gallery dir exceeds it, evict
        no-detection-first then detected, never pinned / not-yet-analyzed.
        Defaults to ``REACHY_GUARD_GALLERY_MAX_GB`` then :data:`MAX_GB_DEFAULT`.
    now:
        Injectable clock (returns epoch seconds) so the age pass is testable
        without sleeping. Defaults to :func:`time.time`.
    """

    def __init__(
        self,
        root: Path | None = None,
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
        max_age_days: int | None = None,
        max_dir_gb: float | None = None,
        now=None,
    ) -> None:
        self.root = Path(root) if root is not None else default_gallery_dir()
        self.max_items = (
            max_items if max_items is not None
            else _env_int("REACHY_GUARD_GALLERY_MAX_ITEMS", MAX_ITEMS_DEFAULT)
        )
        self.max_bytes = (
            max_bytes if max_bytes is not None
            else _env_int("REACHY_GUARD_GALLERY_MAX_BYTES", MAX_BYTES_DEFAULT)
        )
        self.max_age_days = (
            max_age_days if max_age_days is not None
            else _env_age_days("REACHY_GUARD_GALLERY_MAX_AGE_DAYS",
                               MAX_AGE_DAYS_DEFAULT)
        )
        self.max_dir_gb = (
            max_dir_gb if max_dir_gb is not None
            else _env_float("REACHY_GUARD_GALLERY_MAX_GB", MAX_GB_DEFAULT)
        )
        self._now = now if now is not None else time.time
        self._seq = 0
        self._session = "sess-0"
        # Thread lock for the _seq read-modify-write in save() so concurrent
        # burst-capture and patrol calls can't collide on the same entry id.
        self._seq_lock = threading.Lock()

    # -- session ----------------------------------------------------------

    def new_session(self, ts: float) -> str:
        """Mark the start of a guard session; tag subsequent saves with it.

        The store is FLAT (all sessions share the root) with global
        oldest-first retention — the session id only travels in each sidecar so
        the gallery view can group/label by patrol. Returns the session id.
        """
        self._session = f"sess-{int(ts)}"
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.debug("guard.gallery: mkdir failed (non-fatal)", exc_info=True)
        return self._session

    # -- write ------------------------------------------------------------

    def save(
        self,
        jpeg_bytes: bytes,
        *,
        ts: float,
        body_yaw: float | None = None,
        head_hint: str | None = None,
    ) -> str | None:
        """Persist one captured frame + its metadata sidecar. Returns the id.

        Best-effort: returns the entry id on success, ``None`` on any failure
        (logged at debug) so the patrol's capture loop never sees an exception.
        Retention is enforced AFTER the write so the newest frame is always
        kept. The frame starts ``analyzed=False`` (the detector hasn't ruled on
        it yet) so it is exempt from pruning until its verdict lands.
        """
        if not jpeg_bytes:
            return None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with self._seq_lock:
                self._seq = (self._seq + 1) % 10000
                eid = f"{int(ts * 1000):013d}-{self._seq:04d}"
            meta: dict[str, Any] = {
                "id": eid,
                "ts": ts,
                "session": self._session,
                "body_yaw": body_yaw,
                "head_hint": head_hint,
                "detections": [],
                "pinned": False,
                "analyzed": False,
            }
            jpg_path = self.root / f"{eid}.jpg"
            self._atomic_write(jpg_path, jpeg_bytes)
            try:
                self._atomic_write(
                    self.root / f"{eid}.json",
                    json.dumps(meta).encode("utf-8"),
                )
            except Exception:
                # Rollback the jpg so we don't leave an orphan that _is_exempt()
                # (missing-sidecar → exempt) would never prune.
                try:
                    jpg_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            self._prune()
            self._maybe_rotate_unidentified()
            return eid
        except Exception:  # noqa: BLE001 — capture must never crash the patrol
            log.debug("guard.gallery: save failed (non-fatal)", exc_info=True)
            return None

    def _patch_sidecar(self, eid: str, **fields) -> bool:
        """Merge ``fields`` into an entry's sidecar (read-modify-atomic-write).

        Shared by the annotate / pin / mark-analyzed helpers. Validates the id,
        is best-effort (returns whether it wrote), and never raises."""
        if not _ID_RE.match(eid or ""):
            return False
        side = self.root / f"{eid}.json"
        try:
            with self._sidecar_lock():
                meta = json.loads(side.read_text("utf-8"))
                meta.update(fields)
                self._atomic_write(side, json.dumps(meta).encode("utf-8"))
            return True
        except Exception:  # noqa: BLE001
            log.debug("guard.gallery: sidecar patch failed (non-fatal)",
                      exc_info=True)
            return False

    def annotate(self, eid: str, detections: list[dict]) -> bool:
        """Attach detection metadata to an already-saved entry's sidecar.

        Called right after :meth:`save` once the detector has run on the frame
        (capture and detect are separate phases). This MARKS the frame analyzed
        even when ``detections`` is empty — calling ``annotate(eid, [])`` is the
        detector recording a "nothing here" verdict, which makes the frame
        evictable as a no-detection frame. Best-effort; returns whether the
        sidecar was updated.
        """
        return self._patch_sidecar(
            eid, detections=list(detections), analyzed=True)

    def mark_analyzed(self, eid: str) -> bool:
        """Flag a frame as ruled-on by the detector WITHOUT changing detections.

        For the no-detection path: the detector ran and saw nothing, so we
        record the analysis verdict (so the age/disk passes may evict the frame)
        while leaving ``detections`` empty. Best-effort; returns whether the
        sidecar was updated."""
        return self._patch_sidecar(eid, analyzed=True)

    def pin(self, eid: str) -> bool:
        """Pin a frame so it is NEVER auto-deleted by any retention pass.

        Best-effort; returns whether the sidecar was updated. Pin is sticky
        across sweeps until :meth:`unpin`."""
        return self._patch_sidecar(eid, pinned=True)

    def unpin(self, eid: str) -> bool:
        """Clear a frame's pin, returning it to normal detection-aware
        retention. Best-effort; returns whether the sidecar was updated."""
        return self._patch_sidecar(eid, pinned=False)

    def annotate_consensus(
        self,
        eid: str,
        *,
        yolo_detections: list[dict],
        llm_labels: "list[str] | None",
        llm_description: str = "",
    ) -> bool:
        """M99 — record the detector+deep-pass consensus on an entry (additive).

        The detector's own labels are preserved under ``_yolo`` (the list of
        label strings) so nothing the fast tier saw is lost. When the LLM ran,
        its verdict TRUMPS the detector: ``detections`` is REPLACED by the LLM's
        labels (as lightweight ``{"label": ..., "source": "llm"}`` dicts) and a
        one-line ``llm_description`` is stored. The ``consensus`` field records
        ``verified`` / ``preliminary`` / ``disputed`` per :func:`compute_consensus`.

        ``llm_labels is None`` means no deep pass ran (endpoint unconfigured /
        disabled / failed): we keep the detector's ``detections`` as-is and just
        stamp ``consensus = preliminary`` + ``_yolo``. Either way the frame is
        marked ``analyzed`` (the detector ruled on it). Best-effort; returns
        whether the sidecar was updated.
        """
        if not _ID_RE.match(eid or ""):
            return False
        side = self.root / f"{eid}.json"
        try:
            with self._sidecar_lock():
                meta = json.loads(side.read_text("utf-8"))
                yolo_labels = [
                    d.get("label") for d in (yolo_detections or [])
                    if isinstance(d, dict) and d.get("label")
                ]
                meta["_yolo"] = yolo_labels
                consensus = compute_consensus(yolo_labels, llm_labels)
                meta["consensus"] = consensus
                meta["analyzed"] = True
                if llm_labels is not None:
                    # LLM verdict REPLACES the detector's detections (it trumps).
                    meta["detections"] = [
                        {"label": lab, "source": "llm"} for lab in llm_labels
                    ]
                    meta["llm_description"] = llm_description or ""
                elif "detections" not in meta:
                    meta.setdefault("detections", list(yolo_detections or []))
                self._atomic_write(side, json.dumps(meta).encode("utf-8"))
            return True
        except Exception:  # noqa: BLE001
            log.debug("guard.gallery: annotate_consensus failed (non-fatal)",
                      exc_info=True)
            return False

    def annotate_sequence_summary(
        self, eid: str, *, summary: str, member_ids: "list[str] | None" = None,
    ) -> bool:
        """M101 — store a one-line BURST-SEQUENCE summary on a frame's sidecar.

        The summary is written to the *representative* frame of a burst sequence
        (additive ``burst_summary`` field) along with the ids of the frames the
        sequence spans (``burst_members``) so the gallery/WebUI can surface "N
        frames over Ns: <summary>" for an intruder event. Purely additive — it
        never touches ``detections`` / ``consensus`` / ``analyzed`` — so a frame
        that already carries an LLM verdict keeps it. Best-effort; returns
        whether the sidecar was updated."""
        fields: dict = {"burst_summary": summary or ""}
        if member_ids is not None:
            fields["burst_members"] = list(member_ids)
        return self._patch_sidecar(eid, **fields)

    # -- read (WebUI side) ------------------------------------------------

    def list_entries(
        self, *, offset: int = 0, limit: int | None = None,
        show_unconfirmed: bool = False,
    ) -> list[dict]:
        """Entries' metadata, NEWEST first. Best-effort, skips bad sidecars.

        ``offset``/``limit`` page the (newest-first) list so the WebUI can show
        one page at a time instead of rendering the whole RAM gallery into the
        DOM at once. ``limit=None`` returns everything from ``offset`` on.

        M99 — ``disputed`` frames (the deep-pass LLM denied the detector) are
        HIDDEN unless ``show_unconfirmed=True``; ``verified`` and ``preliminary``
        frames (and frames with no ``consensus`` field at all — pre-M99 / quiet
        background frames) always show. Filtering happens BEFORE paging so the
        page window is over the visible set.
        """
        out: list[dict] = []
        try:
            sidecars = sorted(self._entry_paths("json"))
        except OSError:
            return out
        for side in sidecars:
            try:
                out.append(json.loads(side.read_text("utf-8")))
            except Exception:  # noqa: BLE001 — one bad sidecar never breaks the list
                continue
        if not show_unconfirmed:
            out = [m for m in out if m.get("consensus") != CONSENSUS_DISPUTED]
        # Newest first by capture timestamp (id sorts the same; ts is friendlier).
        out.sort(key=lambda m: m.get("ts", 0), reverse=True)
        offset = max(0, offset)
        if limit is None:
            return out[offset:]
        return out[offset:offset + max(0, limit)]

    def read_image(self, eid: str) -> bytes | None:
        """Raw JPEG bytes for an entry, or ``None``. Path-traversal-safe.

        The id must match the strict ``<ms>-<seq>`` shape AND the resolved file
        must sit inside the gallery root — so a crafted id from the WebUI can't
        read an arbitrary file.
        """
        if not _ID_RE.match(eid or ""):
            return None
        try:
            path = (self.root / f"{eid}.jpg").resolve()
            root = self.root.resolve()
            if root not in path.parents:
                return None
            return path.read_bytes()
        except (OSError, ValueError):
            return None

    def count(self) -> int:
        """Number of images currently retained (cheap; for tests/telemetry)."""
        try:
            return len(self._entry_paths("jpg"))
        except OSError:
            return 0

    # -- internals --------------------------------------------------------

    def _read_meta(self, jpg_path: Path) -> dict | None:
        """An entry's sidecar dict, or ``None`` if missing / unreadable."""
        try:
            return json.loads(jpg_path.with_suffix(".json").read_text("utf-8"))
        except Exception:  # noqa: BLE001
            return None

    def _is_labelled(self, jpg_path: Path) -> bool:
        """Whether an entry HAS a detection (the M100 :func:`has_detection`
        rule: non-empty detections AND consensus not disputed). A missing or
        unreadable sidecar counts as NO detection (so it's evictable first)."""
        meta = self._read_meta(jpg_path)
        return has_detection(meta) if meta is not None else False

    def _is_exempt(self, jpg_path: Path) -> bool:
        """The never-delete classes: pinned OR not-yet-analyzed.

        A missing / unreadable sidecar is treated as exempt too — we never
        delete a frame we can't reason about (it is neither confirmed-empty nor
        confirmed-analyzed)."""
        meta = self._read_meta(jpg_path)
        if meta is None:
            return True
        return bool(meta.get("pinned")) or not is_analyzed(meta)

    def prune_unidentified(self, *, keep_recent: int = 5) -> int:
        """Rotate out NO-DETECTION frames (no CV detection), keeping the newest
        ``keep_recent`` regardless.

        The most-recent frames are always retained so the live "recent" strip
        shows raw recency (a frame may also be awaiting its ``annotate``); only
        the OLDER archive is filtered down to frames that actually identified
        something — by the time a frame ages past ``keep_recent`` its detection
        pass has long completed. Pinned and not-yet-analyzed frames are NEVER
        rotated. Best-effort: returns the number removed and never raises into
        the patrol loop.
        """
        try:
            jpgs = sorted(self._entry_paths("jpg"))  # oldest first
        except OSError:
            return 0
        keep_recent = max(0, keep_recent)
        if len(jpgs) <= keep_recent:
            return 0
        older = jpgs if keep_recent == 0 else jpgs[:-keep_recent]
        removed = 0
        for p in older:
            if self._is_exempt(p):
                continue                 # pinned / not-yet-analyzed -> keep
            if not self._is_labelled(p):
                self._remove_entry(p)
                removed += 1
        if removed:
            log.debug("guard.gallery: rotated %d unidentified frame(s)", removed)
        return removed

    def _maybe_rotate_unidentified(self) -> None:
        """Apply :meth:`prune_unidentified` when the operator setting is on.

        Reads ``guard.settings`` live (best-effort) so a dashboard toggle takes
        effect on the next capture. A read/import failure simply skips rotation
        — the count/byte caps in ``_prune`` still bound the gallery."""
        try:
            from . import settings as gs
            if not gs.gallery_rotate_unidentified():
                return
            self.prune_unidentified(keep_recent=gs.GALLERY_RECENT_KEEP)
        except Exception:  # noqa: BLE001 — rotation is a nicety, never load-bearing
            log.debug("guard.gallery: rotate-unidentified skipped (non-fatal)",
                      exc_info=True)

    def sweep_retention(self) -> int:
        """Run the FULL M100 retention priority once: AGE then DISK/COUNT.

        Detection-aware throughout — pinned and not-yet-analyzed frames are
        never deleted by any pass; no-detection frames are always evicted before
        detected ones. Safe to call each sweep before analysis. Best-effort:
        returns the total number of entries removed and never raises."""
        removed = self._age_pass()
        removed += self._prune()
        return removed

    def _age_pass(self) -> int:
        """Delete NO-DETECTION frames older than ``max_age_days``.

        Detected + pinned + not-yet-analyzed frames are exempt. ``max_age_days
        <= 0`` disables the pass entirely. Best-effort: returns the count
        removed and never raises."""
        if self.max_age_days <= 0:
            return 0
        try:
            jpgs = sorted(self._entry_paths("jpg"))
        except OSError:
            return 0
        cutoff = self._now() - self.max_age_days * _SECONDS_PER_DAY
        removed = 0
        for p in jpgs:
            meta = self._read_meta(p)
            if meta is None:
                continue                          # unreadable -> exempt
            if meta.get("pinned") or not is_analyzed(meta):
                continue                          # never-delete classes
            if has_detection(meta):
                continue                          # detected -> exempt
            if meta.get("ts", 0) < cutoff:
                self._remove_entry(p)
                removed += 1
        if removed:
            log.debug("guard.gallery: age-pass dropped %d old no-detection "
                      "frame(s) (> %d days)", removed, self.max_age_days)
        return removed

    def _prune(self) -> int:
        """Enforce the COUNT (``max_items``) and DISK (``max_dir_gb`` /
        ``max_bytes``, whichever is tighter) ceilings, detection-aware.

        Eviction order: NO-DETECTION frames first, then detected, OLDEST-FIRST
        within each group. Pinned and not-yet-analyzed frames are NEVER evicted
        — if a ceiling can only be met by deleting them, we log a warning and
        stop (RAM stays over budget rather than dropping a pinned keepsake or a
        frame the analysis pipeline hasn't processed). The single newest entry
        is also exempt: it may still be awaiting its ``annotate`` (it is also
        not-yet-analyzed, but this is explicit belt-and-braces).

        Result: a frame with an identified object is never rotated out of the
        RAM-backed gallery while a plain background frame could go instead.
        Returns the number of entries removed. Best-effort; never raises.
        """
        try:
            jpgs = sorted(self._entry_paths("jpg"))  # lexicographic == oldest first
        except OSError:
            return 0
        if not jpgs:
            return 0

        # The disk ceiling is the tighter of the legacy byte cap and the GiB
        # knob, so neither relaxes the other when both are set.
        byte_cap = min(self.max_bytes, int(self.max_dir_gb * _BYTES_PER_GB))

        sizes: list[tuple[Path, int]] = []
        total = 0
        for p in jpgs:
            try:
                sz = p.stat().st_size
            except OSError:
                sz = 0
            sizes.append((p, sz))
            total += sz

        n = len(sizes)
        if n <= self.max_items and total <= byte_cap:
            return 0  # within both ceilings — no sidecar reads, no eviction

        newest = sizes[-1][0]  # exempt the most-recent capture (annotate pending)
        # Candidates exclude the newest AND any never-delete (pinned /
        # not-yet-analyzed) frame. Then order: no-detection first, then
        # detected; oldest-first within each (sizes is already oldest-first and
        # the sort is stable, so age order is preserved inside each group).
        candidates = [
            (p, sz) for (p, sz) in sizes
            if p != newest and not self._is_exempt(p)
        ]
        candidates.sort(key=lambda ps: 0 if not self._is_labelled(ps[0]) else 1)

        removed = 0
        for path, sz in candidates:
            if n <= self.max_items and total <= byte_cap:
                break
            self._remove_entry(path)
            total -= sz
            n -= 1
            removed += 1

        if n > self.max_items or total > byte_cap:
            # Only pinned / not-yet-analyzed (and the exempt newest) remain, yet
            # still over budget — we DON'T delete them. Warn so the operator can
            # raise the cap or unpin something.
            log.warning(
                "guard.gallery: over budget (n=%d/%d, bytes=%d/%d) but only "
                "pinned / not-yet-analyzed frames remain — not deleting them",
                n, self.max_items, total, byte_cap)
        return removed

    def _remove_entry(self, jpg: Path) -> None:
        """Remove an image and its sidecar; never raises."""
        for p in (jpg, jpg.with_suffix(".json")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                log.debug("guard.gallery: unlink %s failed", p, exc_info=True)

    def _entry_paths(self, suffix: str) -> "list[Path]":
        """Entry files of a suffix ('jpg'/'json'), EXCLUDING non-entry files.

        pathlib's ``glob('*.jpg')`` matches dotfiles, so a leftover ``.tmp-*``
        atomic-write temp (from a crash mid-write) would appear as a PHANTOM
        entry that sorts first (oldest) and inflates count()/retention budgets.
        Only ``<id>`` stems matching :data:`_ID_RE` are real entries; this also
        skips the ``.sidecar.lock`` file."""
        return [q for q in self.root.glob(f"*.{suffix}")
                if _ID_RE.match(q.stem or "")]

    @contextmanager
    def _sidecar_lock(self):
        """Cross-PROCESS advisory lock serialising sidecar read-modify-writes.

        The WebUI pin/unpin path and the patrol/backfill annotate path run in
        SEPARATE processes (uvicorn sidecar vs guardian). Both do
        read-JSON -> mutate -> atomic-write; os.replace makes each write atomic
        but not the read-modify-write as a whole, so without this they race and
        last-writer-wins on the WHOLE dict — a pin could silently drop a freshly
        written ``consensus``/``detections`` (demoting a real detection frame to
        evictable), or an annotate could drop a pin. One process-shared lock
        file serialises them; the critical section is a tiny JSON rewrite so
        contention is negligible, and flock releases automatically if a holder
        dies. Best-effort: if locking is unavailable we proceed unlocked rather
        than fail the write (matches the module's never-raise contract)."""
        lock_path = self.root / ".sidecar.lock"
        fh = None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "w")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except Exception:  # noqa: BLE001 — locking unavailable -> best-effort
            if fh is not None:
                try:
                    fh.close()
                except Exception:  # noqa: BLE001
                    pass
                fh = None
        try:
            yield
        finally:
            if fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()

    def _atomic_write(self, path: Path, data: bytes) -> None:
        """Write bytes via tmp-file + os.replace so a reader never sees a
        half-written image or sidecar (same-dir tmp keeps the rename atomic)."""
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

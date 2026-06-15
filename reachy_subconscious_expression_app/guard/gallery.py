"""Guard-mode photo gallery — tmpfs-backed, RAM-aware retention.

Every frame the patrol captures is persisted here as an ``<id>.jpg`` image
plus an ``<id>.json`` sidecar of metadata (timestamp, look position,
detections) so the WebUI can offer a *gallery view* to scrub back through what
the robot saw. The live ``/guard/stream`` only ever holds the single latest
frame; this is the durable record across a whole patrol.

Storage lives under a **tmpfs** root (``/tmp`` by default — RAM-backed on this
Pi, so ZERO SD-card wear, matching the operator's "don't wear out the disk"
constraint). The trade-off is volatility: the gallery is cleared on reboot,
which is fine for a session you scrub back through live or shortly after.

Because tmpfs spends RAM, retention is **bounded and self-pruning**: a rolling
cap by image COUNT *and* by total BYTES, deleting the OLDEST images first when
either ceiling is crossed, so a long quiet patrol can never grow the gallery
without limit. Both caps are env-overridable.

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
  REACHY_GUARD_GALLERY_DIR        gallery root (default /tmp/reachy-guard-gallery)
  REACHY_GUARD_GALLERY_MAX_ITEMS  image-count cap (default 300)
  REACHY_GUARD_GALLERY_MAX_BYTES  total-bytes cap (default 100 MiB)
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger("guard_gallery")

GALLERY_DIR_DEFAULT = Path("/tmp/reachy-guard-gallery")
MAX_ITEMS_DEFAULT = 300
MAX_BYTES_DEFAULT = 100 * 1024 * 1024  # 100 MiB of RAM-backed tmpfs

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
    y = {str(s).lower() for s in (yolo_labels or [])}
    l = {str(s).lower() for s in (llm_labels or [])}
    return CONSENSUS_VERIFIED if (y & l) else CONSENSUS_DISPUTED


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


class GuardGallery:
    """A bounded, tmpfs-backed store of captured patrol frames + metadata.

    Parameters
    ----------
    root:
        Gallery directory. Defaults to :func:`default_gallery_dir`. Created
        lazily on first write.
    max_items / max_bytes:
        Retention ceilings. Default to the ``REACHY_GUARD_GALLERY_MAX_*`` env
        vars, then the module constants. Pruning deletes oldest-first the
        instant a write would breach either.
    """

    def __init__(
        self,
        root: Path | None = None,
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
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
        self._seq = 0
        self._session = "sess-0"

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
        kept.
        """
        if not jpeg_bytes:
            return None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._seq = (self._seq + 1) % 10000
            eid = f"{int(ts * 1000):013d}-{self._seq:04d}"
            meta: dict[str, Any] = {
                "id": eid,
                "ts": ts,
                "session": self._session,
                "body_yaw": body_yaw,
                "head_hint": head_hint,
                "detections": [],
            }
            self._atomic_write(self.root / f"{eid}.jpg", jpeg_bytes)
            self._atomic_write(
                self.root / f"{eid}.json",
                json.dumps(meta).encode("utf-8"),
            )
            self._prune()
            self._maybe_rotate_unidentified()
            return eid
        except Exception:  # noqa: BLE001 — capture must never crash the patrol
            log.debug("guard.gallery: save failed (non-fatal)", exc_info=True)
            return None

    def annotate(self, eid: str, detections: list[dict]) -> bool:
        """Attach detection metadata to an already-saved entry's sidecar.

        Called right after :meth:`save` once the detector has run on the frame
        (capture and detect are separate phases). Best-effort; returns whether
        the sidecar was updated.
        """
        if not _ID_RE.match(eid or ""):
            return False
        side = self.root / f"{eid}.json"
        try:
            meta = json.loads(side.read_text("utf-8"))
            meta["detections"] = list(detections)
            self._atomic_write(side, json.dumps(meta).encode("utf-8"))
            return True
        except Exception:  # noqa: BLE001
            log.debug("guard.gallery: annotate failed (non-fatal)", exc_info=True)
            return False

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
        stamp ``consensus = preliminary`` + ``_yolo``. Best-effort; returns
        whether the sidecar was updated. This ONLY edits metadata — retention /
        prune logic is untouched (M100 owns that).
        """
        if not _ID_RE.match(eid or ""):
            return False
        side = self.root / f"{eid}.json"
        try:
            meta = json.loads(side.read_text("utf-8"))
            yolo_labels = [
                d.get("label") for d in (yolo_detections or [])
                if isinstance(d, dict) and d.get("label")
            ]
            meta["_yolo"] = yolo_labels
            consensus = compute_consensus(yolo_labels, llm_labels)
            meta["consensus"] = consensus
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
            sidecars = sorted(self.root.glob("*.json"))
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
            return sum(1 for _ in self.root.glob("*.jpg"))
        except OSError:
            return 0

    # -- internals --------------------------------------------------------

    def _is_labelled(self, jpg_path: Path) -> bool:
        """Whether an entry's sidecar carries any detections. A missing or
        unreadable sidecar counts as UNLABELLED (so it's evictable first)."""
        try:
            meta = json.loads(jpg_path.with_suffix(".json").read_text("utf-8"))
            return bool(meta.get("detections"))
        except Exception:  # noqa: BLE001
            return False

    def prune_unidentified(self, *, keep_recent: int = 5) -> int:
        """Rotate out UNLABELLED frames (no CV detection), keeping the newest
        ``keep_recent`` regardless.

        The most-recent frames are always retained so the live "recent" strip
        shows raw recency (a frame may also be awaiting its ``annotate``); only
        the OLDER archive is filtered down to frames that actually identified
        something — by the time a frame ages past ``keep_recent`` its detection
        pass has long completed. Best-effort: returns the number removed and
        never raises into the patrol loop.
        """
        try:
            jpgs = sorted(self.root.glob("*.jpg"))  # oldest first
        except OSError:
            return 0
        keep_recent = max(0, keep_recent)
        if len(jpgs) <= keep_recent:
            return 0
        older = jpgs if keep_recent == 0 else jpgs[:-keep_recent]
        removed = 0
        for p in older:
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

    def _prune(self) -> None:
        """Enforce both ceilings (count, bytes), but PRIORITISE keeping frames
        that captured something: evict UNLABELLED frames (no detections) before
        any labelled one, oldest-first within each group. The single newest
        entry is never evicted — it may still be awaiting its ``annotate`` — so
        a frame that's about to be labelled isn't dropped out from under it.

        Result: a frame with an identified object is never rotated out of the
        RAM-backed gallery while a plain background frame could go instead.
        """
        try:
            jpgs = sorted(self.root.glob("*.jpg"))  # lexicographic == oldest first
        except OSError:
            return
        if not jpgs:
            return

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
        if n <= self.max_items and total <= self.max_bytes:
            return  # within both ceilings — no sidecar reads, no eviction

        newest = sizes[-1][0]  # exempt the most-recent capture (annotate pending)
        # Order eviction candidates: unlabelled first, then labelled; oldest
        # first within each (sizes is already oldest-first, and the sort is
        # stable, so age order is preserved inside each group).
        candidates = [(p, sz) for (p, sz) in sizes if p != newest]
        candidates.sort(key=lambda ps: 0 if not self._is_labelled(ps[0]) else 1)

        for path, sz in candidates:
            if n <= self.max_items and total <= self.max_bytes:
                break
            self._remove_entry(path)
            total -= sz
            n -= 1

    def _remove_entry(self, jpg: Path) -> None:
        """Remove an image and its sidecar; never raises."""
        for p in (jpg, jpg.with_suffix(".json")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                log.debug("guard.gallery: unlink %s failed", p, exc_info=True)

    def _atomic_write(self, path: Path, data: bytes) -> None:
        """Write bytes via tmp-file + os.replace so a reader never sees a
        half-written image or sidecar (same-dir tmp keeps the rename atomic)."""
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

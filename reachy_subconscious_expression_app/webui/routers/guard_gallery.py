"""Guard-mode gallery routes (``/guard/gallery``, ``/guard/gallery/image/{id}``,
``/guard/latest_capture``, ``/guard/panorama`` [+ ``?session=`` and
``/guard/panorama/sessions``, M109]).

The durable companion to the live ``/guard/stream``: where the stream only ever
holds the single latest frame, the gallery lets the operator **scrub back
through every frame the patrol saved** (each tagged with the look-position it
was shot from, the time, and any detections).

The frames live in the tmpfs guard gallery written by the guardian
(``guard.gallery.GuardGallery``); this router is the read side and runs in the
WebUI sidecar process, so it constructs its own ``GuardGallery`` pointing at the
same env-resolved directory.

PRIVACY: unlike ``/guard/stream`` (refused unless guard mode is *currently*
engaged), the gallery is a historical record meant to be reviewed AFTER a
patrol, so it is NOT gated on the live guard flag — it sits behind the same
FAMILY auth tier as the rest of the operator dashboard. The image route is
path-traversal-safe (the id is validated in ``GuardGallery.read_image``).

M53 register() pattern — mirrors ``guard_stream.py``: the handlers reference the
live ``server`` module captured in ``register(app)`` for the shared auth tier +
error model.
"""

from __future__ import annotations

import time

from fastapi import Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...guard.gallery import GuardGallery
from ...guard import panorama as _panorama
from ...core import live_contracts


# M104 — brief in-memory panorama cache. Stitching is heavy (decode N frames +
# cv2.Stitcher / geometric layout + JPEG encode), and the gallery only gains a
# frame every sweep step, so we cache the rendered JPEG for a few seconds keyed
# on the NEWEST frame id: the cache hits while the gallery is unchanged and is
# invalidated the instant a new frame arrives (or the TTL lapses). Process-local
# and tiny (one entry); the WebUI is single-process.
_PANO_CACHE_TTL_S = 8.0
# M109 — the cache key now also carries the optional ``session`` filter so the
# per-session panorama (``?session=<id>``) and the M104 recent-frames panorama
# (no session) never collide in the one-entry cache.
_pano_cache: dict[str, object] = {"key": None, "bytes": None, "at": 0.0}

# M109 — brief sessions-list cache, same shape/TTL as the panorama cache: keyed
# on the newest frame id (the list only changes when a new frame lands).
_SESSIONS_CACHE_TTL_S = 8.0
_sessions_cache: dict[str, object] = {"key": None, "list": None, "at": 0.0}


class _PinBody(BaseModel):
    """Pin/unpin one gallery frame. ``pinned`` defaults to True (the common
    case — a one-click "keep this"); pass ``pinned=false`` to release it."""

    eid: str
    pinned: bool = True


class _PanBody(BaseModel):
    """A manual guard pan request — either a ``direction`` (one of
    ``left``/``right``/``center``) OR an absolute ``angle`` (base yaw in radians,
    for the WebUI slider). Both are optional at the schema level so the route can
    return a friendly 400 (not a schema 422) when neither/both is given or the
    direction is unknown; the slider sends ``angle``, the buttons ``direction``."""

    direction: str | None = None
    angle: float | None = None


class _PatrolBody(BaseModel):
    """Set the patrol on/off toggle. ``enabled=true`` resumes automatic panning;
    ``false`` pauses it (the patrol holds position but keeps watching + honours
    manual pan). Sticky until changed."""

    enabled: bool


class _HeadPitchBody(BaseModel):
    """Set or clear the sticky head-pitch override. ``pitch`` is an absolute head
    pitch in degrees (0 = level, + = look up), clamped to the safe range;
    ``pitch=null`` CLEARS the override so the sweep controls the head again."""

    pitch: float | None = None


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    ErrorResponse = S.ErrorResponse

    @app.get("/guard/gallery", tags=["control"], dependencies=_FAMILY)
    async def guard_gallery(offset: int = 0, limit: int = 60,
                            show_unconfirmed: int = 0) -> JSONResponse:
        """List saved guard frames, newest first, PAGINATED.

        Returns ``{count, total_on_disk, offset, limit, entries:[…]}`` where
        ``count`` is the **visible** set (same disputed filter as ``entries``)
        and ``total_on_disk`` is all JPGs. ``entries`` is one page (≤ ``limit``).
        ``limit`` is clamped to 1..200.

        M99 — frames the deep pass DISPUTED (the LLM denied the detector) are
        HIDDEN unless ``show_unconfirmed=1``; verified / preliminary / pre-M99
        frames always show. Best-effort: a missing/empty gallery reads back as
        an empty list (200), never an error."""
        offset = max(0, offset)
        limit = max(1, min(limit, 200))
        g = GuardGallery()
        show_unc = bool(show_unconfirmed)
        # count = visible set (same filter as entries) so More/meta match the list.
        # total_on_disk = all JPGs including disputed when filtered out.
        visible = g.list_entries(offset=0, limit=None, show_unconfirmed=show_unc)
        visible_count = len(visible)
        entries = visible[offset:offset + limit]
        return JSONResponse({
            "count": visible_count,
            "total_on_disk": g.count(),
            "offset": offset,
            "limit": limit,
            "entries": entries,
            "show_unconfirmed": show_unc,
        })

    @app.post("/guard/gallery/pin", tags=["control"], dependencies=_FAMILY,
              responses={404: {"model": ErrorResponse,
                              "description": "No gallery frame with that id."}})
    async def guard_gallery_pin(body: _PinBody) -> JSONResponse:
        """M100 — PIN (or unpin) a gallery frame so retention never auto-deletes
        it. Pinned frames are exempt from EVERY prune pass (age, disk, count).

        Body: ``{eid, pinned?}`` — ``pinned`` defaults to True. Returns
        ``{ok, id, pinned}`` on success; 404 if the id is malformed or no frame
        has it (the pin/unpin is a best-effort sidecar patch). FAMILY tier, same
        as the rest of the gallery."""
        g = GuardGallery()
        ok = g.pin(body.eid) if body.pinned else g.unpin(body.eid)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": "gallery frame not found"},
                status_code=404)
        return JSONResponse({"ok": True, "id": body.eid, "pinned": body.pinned})

    @app.get("/guard/gallery/image/{eid}", tags=["control"], dependencies=_FAMILY,
             responses={404: {"model": ErrorResponse,
                              "description": "No gallery frame with that id."}})
    async def guard_gallery_image(eid: str):
        """Raw JPEG bytes for one gallery entry, or 404.

        The id is validated + confined to the gallery root inside
        ``read_image`` (path-traversal-safe), so a crafted id can't read an
        arbitrary file."""
        data = GuardGallery().read_image(eid)
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "gallery frame not found"}, status_code=404)
        return Response(content=data, media_type="image/jpeg")

    @app.get("/guard/latest_capture", tags=["control"], dependencies=_FAMILY,
             responses={404: {"model": ErrorResponse,
                              "description": "No viewable capture in the gallery."}})
    async def guard_latest_capture(prefer_detection: int = 0) -> JSONResponse:
        """M94 — the single capture the top-bar thumbnail should show.

        Read-only selector over the same tmpfs gallery as ``/guard/gallery``:
        by default the newest frame; with ``?prefer_detection=1`` the newest
        frame whose sidecar carries M86 CV detections, falling back to the
        plain newest when no detection-bearing frame exists. Returns
        ``{ok, id, ts, session, url, detections, via_detection}`` where
        ``url`` is the existing ``/guard/gallery/image/{id}`` route (this
        endpoint serves metadata only, never image bytes) and ``detections``
        is the list of detection labels on the chosen frame.

        PRIVACY: IDENTICAL gating to ``/guard/gallery`` — FAMILY tier, NOT
        gated on guard mode being currently engaged (the gallery is a
        historical record; see the module docstring). This route refuses
        exactly when the gallery refuses and adds no new camera surface.
        An empty/missing gallery is a 404 (the thumbnail hides itself)."""
        entries = GuardGallery().list_entries()
        if not entries:
            return JSONResponse(
                {"ok": False, "error": "no captures"}, status_code=404)
        chosen = entries[0]                      # newest-by-time
        via_detection = False
        if prefer_detection:
            for e in entries:                    # newest-first scan
                if e.get("detections"):
                    chosen = e
                    via_detection = True
                    break
        labels = [d.get("label", "?") for d in (chosen.get("detections") or [])]
        return JSONResponse({
            "ok": True,
            "id": chosen.get("id"),
            "ts": chosen.get("ts"),
            "session": chosen.get("session"),
            "url": f"/guard/gallery/image/{chosen.get('id')}",
            "detections": labels,
            "via_detection": via_detection,
        })

    @app.get("/guard/panorama", tags=["control"], dependencies=_FAMILY,
             responses={404: {"model": ErrorResponse,
                              "description": "No usable frames to stitch yet."}})
    async def guard_panorama(session: str | None = Query(default=None)):
        """M104/M109 — angle-stitched PANORAMA of guard frames as JPEG.

        Picks one representative frame per pan-angle bucket (left/center/right
        and more if the sweep has more positions) and stitches them left->right
        into a single wide view. Detection-bearing frames take PRECEDENCE — they
        are composited on top in overlap regions so a detected subject is never
        hidden behind an empty neighbour. cv2.Stitcher does the feature-based
        stitch when no bucket has a detection; otherwise a geometric yaw-based
        layout keeps the detection frame on top. See ``guard.panorama``.

        SCOPE — M109 ``?session=<id>`` stitches just that patrol session's
        frames; OMITTED keeps the M104 behaviour UNCHANGED (the recent frames,
        across sessions). Either way returns ``image/jpeg`` bytes, or 404 when
        there isn't at least one usable frame yet (the UI shows a graceful empty
        state).

        Briefly CACHED (``_PANO_CACHE_TTL_S``) keyed on the newest frame id +
        the session filter so it refreshes as new frames arrive without
        re-stitching on every poll, and the per-session and recent panoramas
        never collide. FAMILY tier and NOT gated on guard mode being engaged —
        same as the rest of the gallery (a historical record). Best-effort: any
        failure -> 404, never a 500."""
        sid = (session or "").strip() or None
        g = GuardGallery()
        # The newest frame id keys the cache (a new frame invalidates it); we
        # always read the recent window to find it even in the session case.
        entries = g.list_entries(limit=_panorama.DEFAULT_RECENT_LIMIT)
        newest = _panorama.newest_entry_id(entries)
        if newest is None:
            return JSONResponse(
                {"ok": False, "error": "no panorama yet"}, status_code=404)
        key = f"{newest}|{sid or ''}"

        now = time.time()
        if (_pano_cache["key"] == key
                and _pano_cache["bytes"] is not None
                and now - float(_pano_cache["at"]) < _PANO_CACHE_TTL_S):
            data = _pano_cache["bytes"]
        else:
            if sid is not None:
                data = _panorama.build_panorama_for_session(g, sid)
            else:
                reps = _panorama.select_panorama_frames(entries)
                data = (_panorama.stitch_panorama(reps, g.read_image)
                        if reps else None)
            _pano_cache["key"] = key
            _pano_cache["bytes"] = data
            _pano_cache["at"] = now

        if not data:
            return JSONResponse(
                {"ok": False, "error": "no panorama yet"}, status_code=404)
        return Response(content=data, media_type="image/jpeg")

    @app.get("/guard/panorama/sessions", tags=["control"], dependencies=_FAMILY)
    async def guard_panorama_sessions() -> JSONResponse:
        """M109 — distinct guard SESSIONS newest-first, for the panorama-mode
        session pager.

        Returns ``{count, sessions:[{session, count, latest_ts}, ...]}`` where
        ``sessions`` is bounded (``_panorama.DEFAULT_SESSIONS_LIMIT``), newest
        first by ``latest_ts``; ``count`` is the number returned. The Guard tab's
        panorama mode loads the latest session prominently and pages the rest;
        click a session -> ``GET /guard/panorama?session=<id>``.

        Briefly CACHED (``_SESSIONS_CACHE_TTL_S``) keyed on the newest frame id
        (the list only changes when a new frame lands). FAMILY tier, NOT gated on
        guard mode being engaged (a historical record). Best-effort: an
        empty/missing gallery reads back as an empty list (200), never an
        error."""
        g = GuardGallery()
        entries = g.list_entries(limit=1)
        newest = _panorama.newest_entry_id(entries)

        now = time.time()
        if (_sessions_cache["key"] == newest
                and _sessions_cache["list"] is not None
                and now - float(_sessions_cache["at"]) < _SESSIONS_CACHE_TTL_S):
            sessions = _sessions_cache["list"]
        else:
            sessions = _panorama.list_sessions(g)
            _sessions_cache["key"] = newest
            _sessions_cache["list"] = sessions
            _sessions_cache["at"] = now

        return JSONResponse({"count": len(sessions), "sessions": sessions})

    @app.post("/guard/pan", tags=["control"], dependencies=_FAMILY,
              responses={400: {"model": ErrorResponse,
                              "description": "Unknown pan direction."}})
    async def guard_pan(body: _PanBody) -> JSONResponse:
        """M102 — QUEUE a manual guard pan: all-the-way LEFT/RIGHT or RECENTER.

        NOT a direct motor command. The guard PatrolController is the sole
        motor owner (M1.7/M62); a direct goto would fight the patrol. Instead
        this WRITES a file-backed pan-request contract
        (``live_contracts.write_pan_request``) that the patrol READS + consumes
        at the top of its NEXT sweep step and honours cooperatively: a
        ``left``/``right`` request steers the sweep to its yaw extreme,
        ``center`` to 0, via the patrol's existing pan path, then it resumes
        normal sweeping.

        Body: ``{direction: left|right|center}`` OR ``{angle: <radians>}`` (the
        slider — an absolute base yaw, clamped to the sweep extent by the patrol).
        400 (with a hint) on an unknown direction, an out-of-range/non-finite
        angle, or neither/both fields. FAMILY tier, like the rest of the guard
        dashboard.

        Only EFFECTIVE while guard is engaged (the patrol must be running to
        consume the request). When guard is idle the request is STILL written
        (best-effort, last-writer-wins) but won't be honoured until the patrol
        next engages; the response carries ``engaged`` so the UI can note that.
        Best-effort: a write failure returns 500-free ``{ok: false}`` (the
        UI surfaces the message) rather than raising."""
        has_angle = body.angle is not None
        has_direction = bool((body.direction or "").strip())
        if has_angle == has_direction:  # neither, or both -> ambiguous
            return JSONResponse(
                {"ok": False,
                 "error": "provide exactly one of 'direction' or 'angle'",
                 "hint": "direction: left|right|center, or angle: radians"},
                status_code=400)

        if has_angle:
            value: "str | float" = float(body.angle)
            resp_key, resp_val = "angle", value
            bad_hint = (f"angle out of range (|yaw| must be <= "
                        f"{live_contracts.PAN_ANGLE_MAX_RAD:.3f} rad and finite)")
        else:
            value = (body.direction or "").strip().lower()
            if value not in live_contracts.PAN_DIRECTIONS:
                return JSONResponse(
                    {"ok": False,
                     "error": f"unknown pan direction: {body.direction!r}",
                     "hint": "Expected one of: left, right, center"},
                    status_code=400)
            resp_key, resp_val = "direction", value
            bad_hint = "could not queue pan request"

        wrote = live_contracts.write_pan_request(value)
        if not wrote:
            # A rejected angle (out of range / non-finite) is a client error.
            return JSONResponse(
                {"ok": False, "error": "could not queue pan request",
                 "hint": bad_hint},
                status_code=400 if has_angle else 200)
        engaged = S._guard_mode_engaged()
        return JSONResponse({
            "ok": True,
            resp_key: resp_val,
            "engaged": engaged,
            "note": None if engaged else (
                "Queued, but guard mode is idle — it will apply when the "
                "patrol next engages."),
        })

    @app.post("/guard/patrol", tags=["control"], dependencies=_FAMILY)
    async def guard_patrol(body: _PatrolBody) -> JSONResponse:
        """Toggle the guard patrol's AUTOMATIC panning on/off.

        Writes the sticky file-backed patrol-enabled flag
        (``live_contracts.write_patrol_enabled``) that the PatrolController reads
        at the top of each sweep step. When OFF the patrol HOLDS its current
        position — it stops panning around on its own but STILL watches
        (captures/detects, so lock-on works) and STILL honours manual pan
        requests. When ON it resumes its normal sweep. Cooperative (no second
        motor owner), like the pan controls.

        Only EFFECTIVE while guard is engaged; written best-effort either way so
        the toggle persists until the patrol next engages. ``engaged`` rides on
        the response so the UI can note an idle guard. FAMILY tier."""
        wrote = live_contracts.write_patrol_enabled(body.enabled)
        if not wrote:
            return JSONResponse(
                {"ok": False, "error": "could not write patrol toggle"},
                status_code=200)
        engaged = S._guard_mode_engaged()
        return JSONResponse({
            "ok": True,
            "enabled": body.enabled,
            "engaged": engaged,
            "note": None if engaged else (
                "Saved, but guard mode is idle — it takes effect when the "
                "patrol next engages."),
        })

    @app.post("/guard/head_pitch", tags=["control"], dependencies=_FAMILY)
    async def guard_head_pitch(body: _HeadPitchBody) -> JSONResponse:
        """Set (or clear) the guard's HEAD-PITCH override (look up/down).

        Writes the sticky head-pitch contract
        (``live_contracts.write_head_pitch``) that the PatrolController reads each
        sweep step and applies as the head pose on every pan — a held nod that
        overrides the sweep's coarse up/down cue. ``pitch`` is degrees (0 = level,
        + = up), clamped to the safe range; ``pitch=null`` CLEARS it so the sweep
        controls the head again. Cooperative (no second motor owner), like the
        pan controls. Open-loop: this commands a target; there is no live pitch
        readback. Effective while engaged; written best-effort either way. 400 on
        a non-finite pitch. FAMILY tier."""
        wrote = live_contracts.write_head_pitch(body.pitch)
        if not wrote:
            return JSONResponse(
                {"ok": False, "error": "invalid head pitch (must be finite)",
                 "hint": f"degrees in [-{live_contracts.HEAD_PITCH_MAX_DEG:.0f}, "
                         f"{live_contracts.HEAD_PITCH_MAX_DEG:.0f}], or null to clear"},
                status_code=400)
        engaged = S._guard_mode_engaged()
        return JSONResponse({
            "ok": True,
            "pitch": live_contracts.read_head_pitch(),
            "engaged": engaged,
            "note": None if engaged else (
                "Saved, but guard mode is idle — it takes effect when the "
                "patrol next engages."),
        })

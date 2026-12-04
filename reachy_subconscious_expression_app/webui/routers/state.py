"""Live read-only state surface — ``/health``, the M49.4 ``/state``
aggregator, the M59.2 ``/transcript`` feed, and the M50 ambient-noise
endpoints (``/ambient_noise/history`` + ``/ambient_noise/thresholds``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change).

The aggregator's ``_state_*`` sub-block helpers, ``_safe``,
``_normalise_transcript_event``, ``_state_model_id`` and the
``StateResponse`` / ``TranscriptResponse`` models DELIBERATELY stay defined
in ``server.py``: the test suite monkeypatches ``server._state_mood`` (etc.)
and reads ``server.StateResponse`` / ``server._MOTOR_STATE_FRESH_S``, so
they must remain attributes of the ``server`` module. The handlers here
resolve them through the live ``server`` module AT CALL TIME (``S._safe(
S._state_mood)``) so those monkeypatches keep being observed — same pattern
as ``routers/guard_stream.py``.

The single-route ambient-history + thresholds helpers
(``_AmbientHistoryResponse``, ``_read_ambient_history``,
``_ambient_bands_view``, ``_ThresholdsBody``, …) moved here with their
routes — nothing else referenced them.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi import Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# Three dots — the SAME module object server.py imports (see the note in
# routers/control.py), so tests that patch ``server.live_contracts.<fn>``
# are observed here too.
from ...core import live_contracts
from ...integrations import rover_charge
from .. import activations as _activations


# ---------- M50.5 — ambient-noise history (time series) ------------------
#
# The M50.1 publisher only writes a point-in-time snapshot; M50.5 adds a
# time-windowed deque (HISTORY_WINDOW_S = 1 h) that the publisher
# rewrites WHOLE to a tmpfs JSON file every tick. This endpoint reads
# that snapshot + filters by ``since_s`` so the Signals tab can render
# a real time-series chart. Request cap is still 5 h; retained rows
# are the 1 h window (#46 item 2).
#
# History was originally a SD-card-resident append-JSONL; rewritten
# 2026-05-17 per user correction "the serverside should just be in
# memory i dont need it wearing out the disk for this". The tmpfs
# snapshot at /tmp/reachy-ambient-noise-history.json is RAM-backed
# (zero SD wear) and survives only as long as the publisher process —
# accepted tradeoff. The endpoint contract (`{ts_now, since_s, count,
# thresholds, samples[]}`) is unchanged.

_AMBIENT_HISTORY_DEFAULT_SINCE_S = 3600   # 1 h
_AMBIENT_HISTORY_MAX_SINCE_S = 18000      # 5 h request cap; publisher keeps 1 h


class _AmbientHistorySample(BaseModel):
    """One entry from the in-memory deque — mirrors the publisher's
    per-entry shape.

    `rms` is nullable because the publisher writes `null` when the conv
    app owns the mic (`suppressed=true`). Keeping the entry in the response
    lets the UI render the suppression gap instead of inferring silence.
    """
    ts: float
    rms: float | None
    classification: str
    suppressed: bool


class _AmbientHistoryResponse(BaseModel):
    """M50.5 — tail of the ambient-noise time series.

    `thresholds` is re-attached at the top level (rather than per-sample)
    so the chart can draw threshold bands without per-entry repetition.
    Read from the live snapshot file (so retuning shows up immediately);
    falls back to the publisher's defaults if the snapshot is missing.
    """
    ts_now: float
    since_s: int
    count: int
    thresholds: dict[str, float]
    samples: list[_AmbientHistorySample]


def _ambient_noise_history_file() -> Path:
    """Resolve the M50.5 in-memory history snapshot file. Delegates to
    ``wakewords.ambient_noise.ambient_noise_history_file()`` so the
    producer and this reader cannot drift apart. Env-overridable via
    REACHY_AMBIENT_NOISE_HISTORY_FILE; default
    ``/tmp/reachy-ambient-noise-history.json`` (tmpfs/RAM)."""
    from reachy_subconscious_expression_app.audio.ambient_noise import (
        ambient_noise_history_file,
    )
    return ambient_noise_history_file()


def _read_ambient_history(path: Path, since_ts: float) -> list[dict]:
    """Filter the tmpfs snapshot (JSON array of entries) to those with
    ``ts >= since_ts``.

    Missing file → empty list (no 500). Malformed JSON → empty list
    (same failure-isolation pattern as `_state_auto_quiet_history`).

    The whole file is one ``json.load`` because the publisher writes
    the whole deque atomically (tmp+rename), so a partial read is
    impossible — no need for the per-line skip logic the JSONL version
    used to carry.
    """
    if not path.exists():
        return []
    try:
        raw = path.read_text()
    except OSError:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []
    out: list[dict] = []
    for row in entries:
        if not isinstance(row, dict):
            continue
        ts = row.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        if ts < since_ts:
            continue
        rms = row.get("rms")
        out.append({
            "ts": float(ts),
            "rms": (float(rms) if isinstance(rms, (int, float)) else None),
            "classification": str(row.get("classification") or "silent"),
            "suppressed": bool(row.get("suppressed", False)),
        })
    return out


# ---------- ambient-noise classification thresholds (editable) -----------
#
# The five noise CLASSES (silent..very_loud) are defined by four ascending
# cutpoints. They drive the live badge, the chart's band lines AND the antenna
# height (a grouped noise meter). The dashboard lets the operator retune them;
# the value is persisted (survives reboot) and the publisher re-reads it live.


class _ThresholdsBody(BaseModel):
    """The four ascending cutpoints, each a normalised RMS in [0, 1]."""

    silent: float
    quiet: float
    normal: float
    loud: float


def _ambient_bands_view() -> list[dict]:
    """The 5 classes with their ``[lo, hi)`` RMS range + the antenna height
    each maps to — everything the UI needs to render the editor + ranges."""
    from reachy_subconscious_expression_app.audio.ambient_noise import thresholds
    from reachy_subconscious_expression_app.behaviours import antenna

    th = thresholds()
    fr = antenna.band_fractions()
    edges = [0.0, th["silent"], th["quiet"], th["normal"], th["loud"], 1.0]
    names = ["silent", "quiet", "normal", "loud", "very_loud"]
    return [
        {
            "name": names[i],
            "lo": round(edges[i], 4),
            "hi": round(edges[i + 1], 4),
            "antenna_pct": round(fr.get(names[i], 0.5) * 100),
        }
        for i in range(5)
    ]



# ---------- M50.3.1 — unified activations timeline ------------------------
#
# One chronological strip that merges recent activation EVENTS across
# subsystems (wake/heard, notifications announced, guard engage, auto-quiet)
# into a single newest-first feed. The merge + per-source isolation live in
# ``webui.activations``; this module only exposes the read-only endpoint +
# its response schema. NO new write surface.


class _ActivationEvent(BaseModel):
    """One normalised row in the merged timeline.

    ``detail`` is a free-form per-kind dict (notifications: message + source +
    urgency; wake: model + score; auto-quiet: rms_avg_at_trigger; state
    transitions: from + to + reason) that the list view renders in full."""

    ts: float
    kind: str
    label: str
    detail: dict = {}
    source: str


class _ActivationsResponse(BaseModel):
    """M50.3.1 — the merged activations feed, newest-first + bounded.

    ``window_s`` echoes the requested look-back window (``None`` = all
    available history) so the client can label the selected 1 h / 6 h / 24 h
    view without re-deriving it."""

    ts_now: float
    window_s: int | None
    count: int
    events: list[_ActivationEvent]


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    _ERR_400 = S._ERR_400

    @app.get("/health", tags=["state"])
    async def health() -> dict:
        return {"ok": True, "ts": time.time()}

    @app.get("/debug/statue_peek", tags=["state"], dependencies=_FAMILY)
    async def statue_peek_view() -> JSONResponse:
        """Issue #89 — read-only peek-view check (metrics only, never images).

        Returns the configured peek pose plus the last guardian occlusion
        report (and, if a published camera JPEG exists and can be decoded,
        a fresh analysis of that frame). Never writes or returns image bytes.
        """
        from ...guardian import statue_peek
        pose = statue_peek.pose_view()
        last = statue_peek.read_peek_view() or {}
        published = live_contracts.read_camera_frame()
        live = statue_peek.analyze_published_jpeg(published) if published else None
        report = live or last
        return JSONResponse({
            "pose": pose,
            "occluded": report.get("occluded") if report else None,
            "bottom_uniformity": report.get("bottom_uniformity") if report else None,
            "bottom_std": report.get("bottom_std") if report else None,
            "frame": "published" if published else "missing",
            "source": "live_frame" if live else ("last_check" if last else None),
            "defaults": {
                "yaw_deg": statue_peek.DEFAULT_YAW_DEG,
                "pitch_deg": statue_peek.DEFAULT_PITCH_DEG,
                "roll_deg": statue_peek.DEFAULT_ROLL_DEG,
                "ease_s": statue_peek.DEFAULT_EASE_S,
                "hold_s": statue_peek.DEFAULT_HOLD_S,
            },
        })

    @app.get("/debug/camera_dash", tags=["state"], dependencies=_FAMILY)
    async def camera_dash_view() -> JSONResponse:
        """Issue #100 — read-only Camera pane snapshot (numbers, no images)."""
        from .. import camera_dash as dash
        return JSONResponse(dash.build_camera_dash(
            S._safe(S._state_guardian),
            S._safe(S._state_subconscious),
        ))

    @app.get("/robot-3d/mesh-index", tags=["state"])
    async def robot_3d_mesh_index() -> JSONResponse:
        """Issue #105 — whether the vendored STL meshes are on disk.

        ``*.stl`` is gitignored, so /glance must not 404-spam missing files.
        Always 200. Names only — never image bytes or home paths.
        """
        mesh_dir = Path(__file__).resolve().parent.parent / "static" / "robot-3d" / "meshes"
        files: list[str] = []
        if mesh_dir.is_dir():
            files = sorted(
                p.name for p in mesh_dir.iterdir()
                if p.suffix.lower() == ".stl" and p.is_file()
            )
        return JSONResponse({
            "ok": True,
            "available": len(files) >= 1,
            "count": len(files),
            "files": files,
        })

    # NOTE: no return annotations on the two response_model routes below —
    # the models live on the server module (S.*) which isn't resolvable from
    # this module's globals; `response_model=` carries the schema instead.
    @app.get("/state", response_model=S.StateResponse, tags=["state"],
             dependencies=_FAMILY)  # issue #56 (C3)
    async def state_aggregator():
        """M49.4 — one-call snapshot of the live system state.

        Replaces a UI's previous fan-out (currently 5+ separate GETs +
        /tmp scrapes) with one stable JSON shape. Sub-block failure is
        isolated: a broken helper turns into a `null` field, never a 500.

        See `StateResponse` for the full schema (visible in /docs).
        """
        from datetime import datetime, timezone
        return S.StateResponse(
            ts=datetime.now(tz=timezone.utc).isoformat(),
            subconscious=S._safe(S._state_subconscious),
            conscious=S._safe(S._state_conscious),
            guardian=S._safe(S._state_guardian),
            mood=S._safe(S._state_mood),
            queue=S._safe(S._state_queue),
            quiet_mode=S._safe(S._state_quiet),
            intro_pool_mode=S._safe(S._state_intro_pool_mode),
            current_persona=S._safe(S._state_persona),
            current_voice_engine=S._safe(S._state_voice_engine),
            current_model_id=S._safe(S._state_model_id),
            # M50.3 — sensor + history sub-blocks. Both isolated; missing
            # files yield null / [] rather than 500.
            ambient_noise=S._safe(S._state_ambient_noise),
            auto_quiet_history=S._safe(S._state_auto_quiet_history, default=[]) or [],
            # M59 — conversation-pipeline sub-blocks (guardian state above is
            # already real via _state_guardian). Both isolated: missing files
            # yield null / [] rather than 500.
            conv_backend=S._safe(S._state_conv_backend),
            transcript=S._safe(S._state_transcript, default=[]) or [],
            audio=S._safe(S._state_audio),
            processing_scope=S._safe(S._state_processing_scope),
            processing_plan=S._safe(S._state_processing_plan, default={}) or {},
            think_cue=S._safe(S._state_think_cue),
            voice_path=S._safe(S._state_voice_path) or "local (configured)",
            rover_charge=S._safe(rover_charge.public_status),
        )

    # ---------- M59.2 — transcript + categorisation feed ---------------------
    #
    # The full heard-text + LLM-categorisation feed. /state inlines only a
    # compact tail (_STATE_TRANSCRIPT_TAIL); this endpoint exposes the whole
    # ring with since_s / limit filtering so the Signals tab can poll it
    # independently. `model_id` is the currently-selected expression LLM so
    # the UI can show which model produced the categorisations.

    @app.get("/transcript", response_model=S.TranscriptResponse, tags=["state"],
             dependencies=_FAMILY)  # issue #56 (C3): household speech
    async def transcript_feed(
        since_s: float | None = Query(
            None, description="Keep only events within the last N seconds."
        ),
        limit: int | None = Query(
            None, ge=0, description="Keep only the most recent N events."
        ),
    ):
        """M59.2 — heard-utterance + LLM-categorisation feed (oldest→newest).

        Each row pairs the heard text with the expression LLM's categorisation
        (intent / primitives / intensity). `model_id` names the model that
        produced those categorisations. Missing transcript file → empty list
        (never 500)."""
        events = S._safe(
            lambda: live_contracts.read_transcript_events(since_s=since_s, limit=limit),
            default=[],
        ) or []
        rows = [S._normalise_transcript_event(e) for e in events]
        return S.TranscriptResponse(
            model_id=S._safe(S._state_model_id),
            count=len(rows),
            events=rows,
        )

    # ---------- M50.3.1 — unified activations timeline -------------------
    #
    # FAMILY-tier read-only GET: merges recent activation events across
    # subsystems into one newest-first feed for the Signals tab. The feed
    # carries announced-notification text + wake fires, so it sits behind the
    # family tier (one notch above the public /state snapshot). Every source
    # is read in isolation in ``activations.merge_activations`` — a missing or
    # corrupt contract contributes nothing rather than 500-ing the call.

    _ACTIVATIONS_MAX_LIMIT = 200
    # The Signals-tab window selector offers 1 h / 6 h / 24 h; cap the
    # accepted look-back at 24 h so a hand-rolled query can't ask for an
    # unbounded scan of the ledgers.
    _ACTIVATIONS_MAX_WINDOW_S = 86400

    @app.get(
        "/activations",
        response_model=_ActivationsResponse,
        tags=["state"],
        dependencies=_FAMILY,
        responses={400: _ERR_400},
    )
    async def activations_timeline(
        limit: int = Query(
            _activations.DEFAULT_LIMIT,
            ge=1, le=_ACTIVATIONS_MAX_LIMIT,
            description=(
                "How many of the most-recent merged events to return."
                f" Default {_activations.DEFAULT_LIMIT}, capped at"
                f" {_ACTIVATIONS_MAX_LIMIT}."
            ),
        ),
        window_s: int | None = Query(
            None,
            ge=1, le=_ACTIVATIONS_MAX_WINDOW_S,
            description=(
                "Look-back window in seconds — keep only events newer than"
                " this. Omitted = all available history. The Signals tab"
                " sends 3600 (1 h) / 21600 (6 h) / 86400 (24 h)."
            ),
        ),
    ) -> _ActivationsResponse:
        """M50.3.1 — unified activations timeline (newest-first).

        Merges recent activation events across subsystems into one feed:
        wake-word fires (model + score), announced notifications (message +
        source + urgency), auto-quiet activations (RMS at trigger), and
        guardian lifecycle transitions (from -> to). Each source is read
        read-only and in isolation, so a missing/unreadable contract
        contributes nothing and never raises. ``window_s`` filters to a
        1 h / 6 h / 24 h look-back; every row carries a ``detail`` dict."""
        events_raw = S._safe(
            lambda: _activations.merge_activations(limit=limit, since_s=window_s),
            default=[],
        ) or []
        events = [_ActivationEvent(**e) for e in events_raw]
        return _ActivationsResponse(
            ts_now=time.time(),
            window_s=window_s,
            count=len(events),
            events=events,
        )

    def _ambient_history_thresholds() -> dict[str, float]:
        """Read the live thresholds from the snapshot file so the chart
        bands match what the publisher is currently using. Falls back to the
        publisher defaults if the snapshot is unreadable."""
        from reachy_subconscious_expression_app.audio.ambient_noise import (
            DEFAULT_THRESHOLDS,
        )
        snap = S._safe(S._state_ambient_noise)
        if isinstance(snap, dict):
            th = snap.get("thresholds")
            if isinstance(th, dict) and th:
                try:
                    return {k: float(v) for k, v in th.items()}
                except (TypeError, ValueError):
                    pass
        return dict(DEFAULT_THRESHOLDS)

    @app.get(
        "/ambient_noise/history",
        response_model=_AmbientHistoryResponse,
        tags=["state"],
        dependencies=_FAMILY,  # issue #67: reveals when the room is occupied
        responses={400: _ERR_400},
    )
    async def ambient_noise_history(
        since_s: int = Query(
            _AMBIENT_HISTORY_DEFAULT_SINCE_S,
            ge=1, le=_AMBIENT_HISTORY_MAX_SINCE_S,
            description=(
                "How far back to return samples, in seconds. Default 3600 (1 h),"
                f" request-capped at {_AMBIENT_HISTORY_MAX_SINCE_S} (5 h)."
                " The publisher retains 1 h; a larger since_s still returns"
                " those rows (it is a lower-bound filter, not a required span)."
            ),
        ),
    ) -> _AmbientHistoryResponse:
        """M50.5 — tail of the ambient-noise time series read from the
        tmpfs snapshot the M50.1 publisher rewrites on every ~5 s tick.

        Failure-isolated: missing file → ``{count: 0, samples: []}`` rather
        than 500. Returned `thresholds` come from the live snapshot so the
        chart's band lines match the publisher's current cutpoints.

        The Signals tab's chart calls this once per refresh and replays the
        full window each time — keeps the client stateless and lets the user
        flip between window pills (5 min / 30 min / 1 h / 6 h / 5 h-max)
        without page reloads. History does NOT survive publisher-process
        restart (in-memory deque + tmpfs snapshot, both wiped on
        restart/reboot) — accepted tradeoff per user correction 2026-05-17.
        """
        now = time.time()
        path = _ambient_noise_history_file()
        since_ts = now - float(since_s)
        samples_raw = S._safe(
            lambda: _read_ambient_history(path, since_ts),
            default=[],
        ) or []
        samples = [_AmbientHistorySample(**s) for s in samples_raw]
        return _AmbientHistoryResponse(
            ts_now=now,
            since_s=since_s,
            count=len(samples),
            thresholds=_ambient_history_thresholds(),
            samples=samples,
        )

    @app.get("/ambient_noise/thresholds", tags=["state"], dependencies=_FAMILY)
    async def get_ambient_thresholds() -> dict:
        """Current classification cutpoints + the 5 bands (range + antenna height).

        Read by the Signals tab's classification editor so it can show each class's
        numeric range and the antenna % it maps to."""
        from reachy_subconscious_expression_app.audio.ambient_noise import thresholds

        return {"thresholds": thresholds(), "bands": _ambient_bands_view()}

    @app.post(
        "/ambient_noise/thresholds",
        tags=["state"],
        dependencies=_FAMILY,
        responses={400: _ERR_400},
    )
    async def set_ambient_thresholds(body: _ThresholdsBody) -> JSONResponse:
        """Persist operator-edited cutpoints (FAMILY tier). 400 unless four
        strictly-ascending values in [0, 1]. The guardian's publisher re-reads them
        on its next tick, so a change takes effect live."""
        from reachy_subconscious_expression_app.audio.ambient_noise import (
            set_thresholds,
        )

        if not set_thresholds(body.model_dump()):
            return JSONResponse(
                {"ok": False,
                 "error": "thresholds must be four strictly-ascending values in [0, 1]"},
                status_code=400,
            )
        return JSONResponse(
            {"ok": True, "thresholds": body.model_dump(), "bands": _ambient_bands_view()}
        )

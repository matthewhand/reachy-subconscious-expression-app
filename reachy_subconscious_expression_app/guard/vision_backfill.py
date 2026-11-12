"""M101 — guard vision IDLE-BACKFILL + BURST SUMMARIES.

This module completes the M99/M100/M103 vision pipeline. It is a pure,
READ-mostly companion to the gallery: it reads the durable sidecars the patrol
already wrote and (when the M99 deep-pass endpoint is configured) makes ONE more
pass over the archive so it converges on LLM verdicts, and stitches the M103
burst frames into summarised event sequences. It never opens a robot connection,
never touches the camera, and degrades to a NO-OP when the endpoint is
unconfigured.

Two halves, both reuse the M99 client (``guard.vision_llm.VisionLLMClient`` —
``is_configured`` / ``verify``) and the gallery's ``annotate_consensus`` /
``annotate_sequence_summary`` sidecar writers:

A) IDLE BACKFILL (:func:`run_idle_backfill`)
   When guard is engaged AND caught up (the orchestrator calls us only from the
   idle wait between sweeps, NOT while tracking a live detection) AND the
   endpoint is configured, re-run the deep pass over frames that the fast tier
   already ruled on but the LLM has NOT yet verdicted — i.e. ``consensus`` is
   ``preliminary`` or absent (fast-pass negatives + quiet-label partials).
   Frames already ``verified`` / ``disputed`` carry an LLM verdict and are
   skipped. Candidates are PRIORITISED by timestamp proximity to the nearest
   already-LLM-verified frame, so the archive converges outward from confirmed
   events first. Budgeted (env ``REACHY_VISION_BACKFILL_PER_IDLE``, default 2)
   so it never hammers the endpoint; best-effort; endpoint-gated.

B) BURST SUMMARIES (:func:`run_burst_summaries`)
   M103 captures a burst of consecutive frames during a detection. Group frames
   whose successive timestamps are < ``burst_threshold_seconds`` apart into one
   SEQUENCE (a gap >= the threshold breaks it). For each multi-frame sequence
   that contains at least one detection AND does not already carry a summary,
   send a representative frame (the one richest in detections) to the endpoint
   for ONE concise (<=~20 word) sequence summary, stored on the representative
   frame's sidecar via ``annotate_sequence_summary``. Bounded by the same idle
   budget; best-effort; endpoint-gated.

SAFETY
------
  * Endpoint-gated: every entry point is a no-op unless ``client.is_configured``
    (which itself requires the master enable toggle ON + URL + model). With no
    endpoint the module does NOTHING — the safe ship-dark default.
  * Best-effort + fully failure-isolated: every per-frame deep pass is wrapped;
    a network / parse / sidecar error is swallowed + logged and the backfill
    simply moves on. No method raises into the patrol / orchestrator.
  * Pure perception — never opens a robot connection, never the camera. It only
    reads gallery sidecars + bytes and writes sidecars back.
  * Tests mock the endpoint entirely (``client.verify``) — this module must
    never touch a real network in CI.
"""

from __future__ import annotations

import logging
import os

from . import gallery as _gallery

log = logging.getLogger("guard.vision_backfill")


# ---- budgets / thresholds (env-tunable, read fresh) -----------------------

# How many deep passes the idle backfill may spend per idle invocation. Kept
# small (default 2) so an idle guard nibbles the archive a couple of frames at a
# time instead of hammering the LAN endpoint in a burst. <= 0 disables backfill.
BACKFILL_PER_IDLE_ENV = "REACHY_VISION_BACKFILL_PER_IDLE"
BACKFILL_PER_IDLE_DEFAULT = 2

# Max burst summaries to generate per idle invocation (one deep pass each), so
# summarising a long archive is also paced. <= 0 disables summaries.
BURST_SUMMARY_PER_IDLE_ENV = "REACHY_VISION_BURST_SUMMARY_PER_IDLE"
BURST_SUMMARY_PER_IDLE_DEFAULT = 2

# Two frames whose capture timestamps are closer than this (seconds) belong to
# the SAME burst sequence; a larger gap starts a new one. Defaults a hair above
# the M103 burst interval (1.5s) so a normal burst groups as one sequence while
# the ~1/min idle-patrol frames each stand alone. Env-tunable.
BURST_THRESHOLD_S_ENV = "REACHY_VISION_BURST_THRESHOLD_S"
BURST_THRESHOLD_S_DEFAULT = 3.0

# The prompt steering the endpoint to summarise a burst SEQUENCE in one line.
_SUMMARY_PROMPT = (
    "You are a home security camera reviewing a short burst of frames from one "
    "event. In ONE concise sentence of at most 20 words, summarise what is "
    "happening (who/what, and any action). Reply with the sentence only, no JSON."
)


def _env_int(name: str, default: int) -> int:
    """Read an int from the env; fall back on missing/malformed. Negative is
    meaningful here (disables the pass) so it is honoured, not coerced."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        log.warning("guard.vision_backfill: %s=%r is not an int — using %d",
                    name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    """Read a positive float from the env; fall back on missing/malformed."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        v = float(raw)
        return v if v > 0 else default
    except (TypeError, ValueError):
        log.warning("guard.vision_backfill: %s=%r is not a positive float — "
                    "using %g", name, raw, default)
        return default


def backfill_budget() -> int:
    return _env_int(BACKFILL_PER_IDLE_ENV, BACKFILL_PER_IDLE_DEFAULT)


def burst_summary_budget() -> int:
    return _env_int(BURST_SUMMARY_PER_IDLE_ENV, BURST_SUMMARY_PER_IDLE_DEFAULT)


def burst_threshold_s() -> float:
    return _env_float(BURST_THRESHOLD_S_ENV, BURST_THRESHOLD_S_DEFAULT)


# ---------------------------------------------------------------------------
# Candidate selection + prioritisation (pure — testable with plain dicts)
# ---------------------------------------------------------------------------


def has_llm_verdict(meta: dict) -> bool:
    """Whether the DEEP PASS has already landed a verdict on this frame.

    True iff ``consensus`` is ``verified`` or ``disputed`` — the only two values
    :meth:`gallery.GuardGallery.annotate_consensus` writes when an LLM verdict is
    present. ``preliminary`` (detector-only / endpoint not yet run) and a missing
    ``consensus`` both mean NO verdict yet. (A stored ``burst_summary`` does NOT
    count — that is a sequence caption, not a per-frame verdict.)"""
    if not isinstance(meta, dict):
        return False
    return meta.get("consensus") in (
        _gallery.CONSENSUS_VERIFIED, _gallery.CONSENSUS_DISPUTED)


def is_backfill_candidate(meta: dict) -> bool:
    """Whether a frame WANTS a backfill deep pass.

    A candidate is a frame the fast tier has already ruled on (``is_analyzed``)
    but the LLM has NOT yet verdicted (:func:`has_llm_verdict` False). That set is
    exactly the fast-pass negatives (analyzed, no detection, ``preliminary`` /
    no consensus) AND the quiet-label partials (detector hit, still
    ``preliminary``). Not-yet-analyzed frames are skipped — they are still in the
    live capture/detect pipeline and the patrol owns their first verdict."""
    if not isinstance(meta, dict):
        return False
    if not _gallery.is_analyzed(meta):
        return False
    return not has_llm_verdict(meta)


def _ts(meta: dict) -> float:
    try:
        return float(meta.get("ts", 0.0))
    except (TypeError, ValueError):
        return 0.0


def prioritise_candidates(
    candidates: list[dict], verified: list[dict],
) -> list[dict]:
    """Order backfill candidates by PROXIMITY to existing LLM-verified frames.

    The closer a candidate's timestamp is to the nearest already-verified frame,
    the sooner we deep-pass it — so the archive converges OUTWARD from confirmed
    events (a person walked past at T; the frames either side of T are the most
    valuable to upgrade next). Ties (and the no-verified-frames case) fall back
    to NEWEST-first, so a fresh quiet archive still backfills most-recent first.

    Pure + stable: returns a new list; does not mutate the inputs."""
    verified_ts = [_ts(m) for m in verified]

    def _distance(meta: dict) -> float:
        if not verified_ts:
            return float("inf")
        t = _ts(meta)
        return min(abs(t - vt) for vt in verified_ts)

    # Sort key: (proximity asc, recency desc). ``-ts`` makes newer win ties.
    return sorted(candidates, key=lambda m: (_distance(m), -_ts(m)))


# ---------------------------------------------------------------------------
# A) IDLE BACKFILL
# ---------------------------------------------------------------------------


def run_idle_backfill(
    gallery: "_gallery.GuardGallery",
    client,
    *,
    budget: int | None = None,
) -> int:
    """Re-run the deep pass over preliminary/negative frames. Returns #upgraded.

    No-op (returns 0) when: the client is None / unconfigured, the budget is
    <= 0, or there are no candidates. Otherwise it lists the gallery (including
    ``disputed`` frames so they count as verified neighbours for priority but are
    never re-passed), partitions into already-verified vs. candidates, prioritises
    the candidates by proximity to verified frames, and deep-passes up to
    ``budget`` of them — annotating each via ``gallery.annotate_consensus`` so the
    sidecar converges to ``verified`` / ``disputed``. Every per-frame pass is
    failure-isolated; one bad frame never stops the batch."""
    if client is None or not _is_configured(client):
        return 0
    budget = backfill_budget() if budget is None else budget
    if budget <= 0:
        return 0

    entries = _list_all(gallery)
    if not entries:
        return 0

    verified = [m for m in entries if has_llm_verdict(m)]
    candidates = [m for m in entries if is_backfill_candidate(m)]
    if not candidates:
        return 0

    ordered = prioritise_candidates(candidates, verified)

    upgraded = 0
    for meta in ordered:
        if upgraded >= budget:
            break
        if _backfill_one(gallery, client, meta):
            upgraded += 1
    if upgraded:
        log.info("guard.vision_backfill: upgraded %d frame(s) this idle", upgraded)
    return upgraded


def _backfill_one(gallery, client, meta: dict) -> bool:
    """Deep-pass ONE candidate frame and write its consensus. Best-effort.

    Returns True iff a deep pass actually RAN and produced a verdict (the frame
    converged to verified/disputed). A read miss, an endpoint no-verdict (None),
    or any error returns False so the budget is spent only on real upgrades —
    a None verdict would just re-stamp ``preliminary`` and the frame would be
    re-picked forever, so we don't count it against the budget."""
    eid = meta.get("id")
    if not eid:
        return False
    try:
        jpeg = gallery.read_image(eid)
        if not jpeg:
            return False
        verdict = client.verify(jpeg)  # None when unconfigured / failed
        if verdict is None:
            return False
        yolo_dets = _yolo_detections(meta)
        gallery.annotate_consensus(
            eid,
            yolo_detections=yolo_dets,
            llm_labels=verdict.labels,
            llm_description=verdict.description,
        )
        return True
    except Exception:  # noqa: BLE001 — one bad frame never stops the batch
        log.debug("guard.vision_backfill: backfill of %s failed (non-fatal)",
                  eid, exc_info=True)
        return False


def _yolo_detections(meta: dict) -> list[dict]:
    """Reconstruct the detector's detections for ``annotate_consensus``.

    Prefer the preserved ``_yolo`` label list (written by a prior
    ``annotate_consensus``); otherwise fall back to the live ``detections`` (a
    preliminary frame that has only ever been through the detector). Either way
    we hand back ``[{"label": ...}, ...]`` so the consensus is computed against
    what the fast tier actually saw."""
    yolo = meta.get("_yolo")
    if isinstance(yolo, list) and yolo:
        return [{"label": str(lab)} for lab in yolo if lab]
    dets = meta.get("detections")
    if isinstance(dets, list):
        out = []
        for d in dets:
            if isinstance(d, dict) and d.get("label"):
                out.append({"label": d["label"]})
        return out
    return []


# ---------------------------------------------------------------------------
# B) BURST SUMMARIES
# ---------------------------------------------------------------------------


def group_burst_sequences(
    entries: list[dict], *, threshold_s: float | None = None,
) -> list[list[dict]]:
    """Group frames into burst SEQUENCES by timestamp proximity.

    Frames are sorted oldest-first; a run of frames whose SUCCESSIVE gaps are all
    strictly less than ``threshold_s`` forms one sequence, and a gap >= the
    threshold starts a new one. Returns a list of sequences (each a list of the
    member sidecar dicts, oldest-first). Singletons are included — the caller
    decides what to summarise. Pure; does not mutate the inputs."""
    threshold = burst_threshold_s() if threshold_s is None else threshold_s
    ordered = sorted(entries, key=_ts)
    sequences: list[list[dict]] = []
    current: list[dict] = []
    prev_ts: float | None = None
    for meta in ordered:
        t = _ts(meta)
        if prev_ts is not None and (t - prev_ts) >= threshold:
            sequences.append(current)
            current = []
        current.append(meta)
        prev_ts = t
    if current:
        sequences.append(current)
    return sequences


def _sequence_has_detection(seq: list[dict]) -> bool:
    return any(_gallery.has_detection(m) for m in seq)


def _sequence_summarised(seq: list[dict]) -> bool:
    """True iff ANY member already carries a stored ``burst_summary`` — so we
    summarise each sequence at most once across idle invocations."""
    return any(bool(m.get("burst_summary")) for m in seq)


def _representative(seq: list[dict]) -> "dict | None":
    """Pick the frame to send to the endpoint: the one with the MOST detections
    (richest evidence of the event), ties broken NEWEST-first. Returns None for
    an empty sequence."""
    detected = [m for m in seq if _gallery.has_detection(m)]
    pool = detected or seq
    if not pool:
        return None
    return max(pool, key=lambda m: (len(m.get("detections") or []), _ts(m)))


def run_burst_summaries(
    gallery: "_gallery.GuardGallery",
    client,
    *,
    threshold_s: float | None = None,
    budget: int | None = None,
) -> int:
    """Summarise burst sequences that contain a detection. Returns #summarised.

    No-op (0) when the client is None/unconfigured, the budget is <= 0, or no
    eligible sequence exists. A sequence is ELIGIBLE iff it has >= 2 frames, at
    least one frame has a detection, and it is not already summarised. For each
    (oldest event first), send the representative frame to the endpoint for a
    one-line summary and store it on that frame's sidecar via
    ``gallery.annotate_sequence_summary`` (with the member ids). Budgeted; every
    per-sequence call is failure-isolated."""
    if client is None or not _is_configured(client):
        return 0
    budget = burst_summary_budget() if budget is None else budget
    if budget <= 0:
        return 0

    entries = _list_all(gallery)
    if not entries:
        return 0

    sequences = group_burst_sequences(entries, threshold_s=threshold_s)
    eligible = [
        s for s in sequences
        if len(s) >= 2 and _sequence_has_detection(s) and not _sequence_summarised(s)
    ]
    if not eligible:
        return 0

    summarised = 0
    for seq in eligible:  # oldest event first (group_burst_sequences is sorted)
        if summarised >= budget:
            break
        if _summarise_one(gallery, client, seq):
            summarised += 1
    if summarised:
        log.info("guard.vision_backfill: summarised %d burst sequence(s)",
                 summarised)
    return summarised


def _summarise_one(gallery, client, seq: list[dict]) -> bool:
    """Summarise ONE burst sequence and store it. Best-effort; returns success.

    Sends the representative frame to the endpoint (reusing the M99 ``verify``
    transport via :func:`_summary_text`); a None/empty summary returns False so
    the budget is spent only on real summaries (the sequence is retried next
    idle). Stores the summary + member ids on the representative frame."""
    rep = _representative(seq)
    if rep is None:
        return False
    eid = rep.get("id")
    if not eid:
        return False
    try:
        jpeg = gallery.read_image(eid)
        if not jpeg:
            return False
        summary = _summary_text(client, jpeg, seq)
        if not summary:
            return False
        member_ids = [m.get("id") for m in seq if m.get("id")]
        gallery.annotate_sequence_summary(
            eid, summary=summary, member_ids=member_ids)
        return True
    except Exception:  # noqa: BLE001 — one bad sequence never stops the batch
        log.debug("guard.vision_backfill: summary of %s failed (non-fatal)",
                  eid, exc_info=True)
        return False


def _summary_text(client, jpeg: bytes, seq: list[dict]) -> str:
    """Ask the endpoint for a one-line sequence summary (<=~20 words).

    Reuses the M99 client transport with the burst-summary prompt. The endpoint
    returns free text, not the verdict JSON; we trim it to a single line and
    cap it at 20 words so a chatty model can't store a paragraph. Returns "" on
    any failure (caller treats that as "no summary this pass")."""
    raw = _raw_completion(client, jpeg, _SUMMARY_PROMPT)
    if not raw:
        return ""
    # First non-empty line, whitespace-collapsed, capped to 20 words.
    line = " ".join(raw.strip().split())
    if not line:
        return ""
    words = line.split(" ")
    if len(words) > 20:
        line = " ".join(words[:20])
    return line


def _raw_completion(client, jpeg: bytes, prompt: str) -> str:
    """Run one chat-completion against the M99 endpoint and return the raw
    assistant text (NOT parsed as a verdict). Reuses the client's payload shape +
    live config + transport so a burst summary travels the same configured path
    as a deep pass. Best-effort: returns "" on any failure (incl. httpx absent,
    network/HTTP/timeout, missing content). Never raises.

    The client must be M99's ``VisionLLMClient`` (it exposes ``build_payload``
    and the ``resolve_env`` config family); a test double may instead expose a
    ``summarise(jpeg, prompt) -> str`` shortcut, which we prefer when present."""
    # Test/double shortcut: a client may expose a direct summariser.
    shortcut = getattr(client, "summarise", None)
    if callable(shortcut):
        try:
            return shortcut(jpeg, prompt) or ""
        except Exception:  # noqa: BLE001
            log.debug("guard.vision_backfill: summarise() shortcut failed",
                      exc_info=True)
            return ""

    from . import vision_llm as vl
    try:
        import httpx
    except Exception as e:  # noqa: BLE001
        log.warning("guard.vision_backfill: httpx unavailable, summary disabled: %s", e)
        return ""

    url = vl.resolve_env(vl.VISION_LLM_URL_ENV).rstrip("/")
    model = vl.resolve_env(vl.VISION_LLM_MODEL_ENV)
    key = vl.resolve_env(vl.VISION_LLM_KEY_ENV)
    if not (url and model):
        return ""
    try:
        from ..core.processing_scope import vision_request_allowed
        if not vision_request_allowed(url, model):
            log.error(
                "guard.vision_backfill: refuse model=%s under processing scope",
                model,
            )
            return ""
    except Exception:
        log.error(
            "guard.vision_backfill: scope check failed; fail-closed (no request)"
        )
        return ""

    payload = client.build_payload(jpeg, model=model)
    # Swap in the summary prompt (the first text part).
    try:
        payload["messages"][0]["content"][0]["text"] = prompt
    except (KeyError, IndexError, TypeError):
        return ""

    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        r = httpx.post(f"{url}/chat/completions", headers=headers,
                       json=payload, timeout=vl._timeout_s())
        r.raise_for_status()
        body = r.json()
    except Exception as e:  # noqa: BLE001 — every failure -> no summary
        log.warning("guard.vision_backfill: summary request failed (%s) — skipping", e)
        return ""
    content = vl._extract_message_content(body)
    return content or ""


# ---------------------------------------------------------------------------
# Combined idle entry point (what the orchestrator calls)
# ---------------------------------------------------------------------------


def run_idle_pass(
    gallery: "_gallery.GuardGallery",
    client,
    *,
    backfill: int | None = None,
    summaries: int | None = None,
    threshold_s: float | None = None,
) -> dict:
    """Run BOTH halves of the M101 idle pass once (backfill, then summaries).

    The single call the orchestrator's idle hook makes. Endpoint-gated +
    best-effort: a None/unconfigured client is a no-op returning zeros, and each
    half is independently failure-isolated so one half's error never blocks the
    other. Returns ``{"backfilled": int, "summarised": int}`` for telemetry/tests.
    """
    out = {"backfilled": 0, "summarised": 0}
    if client is None or not _is_configured(client):
        return out
    try:
        out["backfilled"] = run_idle_backfill(gallery, client, budget=backfill)
    except Exception:  # noqa: BLE001
        log.debug("guard.vision_backfill: idle backfill raised (non-fatal)",
                  exc_info=True)
    try:
        out["summarised"] = run_burst_summaries(
            gallery, client, budget=summaries, threshold_s=threshold_s)
    except Exception:  # noqa: BLE001
        log.debug("guard.vision_backfill: burst summaries raised (non-fatal)",
                  exc_info=True)
    return out


# ---- small adapters (kept tiny so the public fns read cleanly) ------------


def _is_configured(client) -> bool:
    """Endpoint gate. True only when the M99 client reports it can run a deep
    pass (master enable ON + URL + model). Any error => not configured."""
    try:
        return bool(client.is_configured())
    except Exception:  # noqa: BLE001
        return False


def _list_all(gallery) -> list[dict]:
    """Every entry's sidecar, INCLUDING disputed frames (we need them as
    verified neighbours for priority and must never re-pass them). Best-effort:
    returns [] on any error."""
    try:
        return gallery.list_entries(show_unconfirmed=True)
    except Exception:  # noqa: BLE001
        log.debug("guard.vision_backfill: gallery list failed (non-fatal)",
                  exc_info=True)
        return []

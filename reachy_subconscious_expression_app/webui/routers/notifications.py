"""Notification API routes (``/notify*``, ``/pre_prompts/consume``,
``/mqtt/status``, ``/notify/narrator``).

This is the HTTP surface for the M20 HA-compatible notification system plus
the M20.8/M20.9/M20.10/M20.12 toggles (quiet, batch-summary-LLM,
intro-pool-mode, interpret-mode), the M21 snooze routes, the M21.5
pre-prompt consume, the M20.14 MQTT subscriber status, and the M22.5
narrator broadcast.

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). Handler bodies are byte-identical.

Two deliberate seams:

  * The request models (``NotificationRequest`` etc.) are imported here from
    the ``notifications`` package — the same late top-level import server.py
    used so FastAPI can resolve the body type hints + emit
    ``components/schemas`` entries.
  * The ``_*_payload`` response-body builders STAY defined in ``server.py``
    because ``server._state_quiet`` (the /state aggregator, which remains in
    server) calls ``_quiet_status_payload``. These handlers call them through
    the live ``server`` module captured in ``register(app)`` so the shared
    builders have exactly one definition.
"""

from __future__ import annotations

import time

from fastapi import Body, Form
from fastapi.responses import JSONResponse
from pydantic import BaseModel


class _NotifyExpressionRequest(BaseModel):
    """Notification-expression toggle: when ON (default), notifications carry a
    body gesture; when OFF they are speech-only."""

    enabled: bool


# M49.1 — request models imported so FastAPI can resolve the type hints on
# the /notify-family route signatures + emit components/schemas entries.
# Imported from the notifications package (same source server.py used).
from reachy_subconscious_expression_app.notifications import (
    NotificationRequest as _NotificationRequest,
    QuietRequest as _QuietRequest,
    BatchSummaryLLMRequest as _BatchSummaryLLMRequest,
    InterpretModeRequest as _InterpretModeRequest,
    IntroPoolModeRequest as _IntroPoolModeRequest,
    SnoozeRequest as _SnoozeRequest,
)


# Curated short aphorism library — every notification chains an aphorism in
# a contrasting voice (the "transition to another voice for some philosophical
# aphorism" feature). Voices are picked from PIPER_VOICES with a different
# choice from the notification voice.
_APHORISMS = [
    "What we know is a drop. What we don't know is an ocean.",
    "The unexamined life is not worth living.",
    "Time is the most precious thing a person can spend.",
    "The mind is not a vessel to be filled, but a fire to be kindled.",
    "Be the change you wish to see.",
    "Every act of attention is an act of love.",
    "Knowledge speaks. Wisdom listens.",
    "We are what we repeatedly do.",
    "He who has a why to live can bear almost any how.",
    "The only true wisdom is in knowing you know nothing.",
]


def register(app) -> None:
    from .. import server as S

    log = S.log
    _FAMILY = S._FAMILY
    _ERR_400 = S._ERR_400
    _ERR_404 = S._ERR_404
    ErrorResponse = S.ErrorResponse
    # Shared response-body builders — single definition lives in server.py
    # (server._state_quiet consumes _quiet_status_payload).
    _quiet_status_payload = S._quiet_status_payload
    _batch_summary_llm_payload = S._batch_summary_llm_payload
    _intro_pool_mode_payload = S._intro_pool_mode_payload
    _interpret_mode_payload = S._interpret_mode_payload

    @app.post("/notify", tags=["notifications"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def notify_endpoint(req: _NotificationRequest) -> JSONResponse:
        """M20 — HA-compatible notification endpoint.

        Accepts the HA notify.notify payload shape: {message, title?, data?}.
        Also accepts our extensions: urgency, source, data.classified.

        Behavior:
          - Validate the payload against NotificationRequest (Pydantic)
          - If urgency is omitted AND data.classified is missing: queue the
            raw notification; the subconscious will classify + announce on
            the next drain tick
          - If data.classified is present: trust it, queue with classification
          - Always returns {ok, id, queued_at} for immediate ack

        HA wiring example (configuration.yaml):
          notify:
            - name: reachy
              platform: rest
              resource: http://reachy-pi:8082/notify
              method: POST_JSON
              message_param_name: message
              title_param_name: title

        M49.1 — body now bound through the Pydantic model so the schema lands
        in `components/schemas`. Invalid bodies still surface as 400 with the
        legacy `{ok: false, error: "bad payload: ...", hint: "..."}` envelope
        via the `_notify_validation_handler` exception handler above.
        """
        from reachy_subconscious_expression_app.notifications import default_queue
        item = default_queue().enqueue(req)
        return JSONResponse({
            "ok": True,
            "id": item.id,
            "received_at": item.received_at,
            "pending": default_queue().stats()["pending"],
        })

    @app.get("/notify/pending", tags=["notifications"], dependencies=_FAMILY)
    async def notify_list_pending() -> JSONResponse:
        """M20 — debug: see what's queued."""
        from reachy_subconscious_expression_app.notifications import default_queue
        items = default_queue().peek_undelivered()
        return JSONResponse({
            "count": len(items),
            "items": [
                {"id": it.id, "received_at": it.received_at,
                 "message": it.request.get("message"),
                 "title": it.request.get("title"),
                 "urgency": it.request.get("urgency"),
                 "source": it.request.get("source")}
                for it in items
            ],
        })

    @app.get("/notify/vocabulary", tags=["notifications"])
    async def notify_vocabulary() -> JSONResponse:
        """Client discoverability — valid enum values for `urgency`, `intent`,
        `prosody`, and `mood_category` fields. Senders should query this once
        at start-up and validate locally so they don't get caught by the
        silent fallback when sending values the receiver doesn't accept."""
        from typing import get_args
        from reachy_subconscious_expression_app import notifications as _n
        out = {
            "urgency": list(get_args(_n.Urgency)),
            "intent": list(get_args(_n.NotifyIntent)),
            "prosody": list(get_args(_n.Prosody)),
        }
        if hasattr(_n, "MoodCategory"):
            out["mood_category"] = list(get_args(_n.MoodCategory))
        return JSONResponse(out)

    @app.get("/notify/queue_backend", tags=["notifications"])
    async def notify_queue_backend() -> JSONResponse:
        """Introspection — which queue implementation is live (JSONL or MQTT)?

        Closes an M20.5 observability gap: env-based picker selects MQTT when
        MQTT_HOST is set + connects successfully, else falls back to JSONL.
        Callers should be able to verify which path is live without reading
        server logs."""
        import os
        from reachy_subconscious_expression_app.notifications import default_queue
        q = default_queue()
        backend = type(q).__name__
        return JSONResponse({
            "backend": backend,
            "kind": "mqtt" if "MQTT" in backend else "jsonl",
            "mqtt_host_env_set": bool(os.environ.get("MQTT_HOST")),
            "jsonl_path": str(getattr(q, "path", "")),
        })

    @app.get("/mqtt/status", tags=["notifications"], dependencies=_FAMILY)
    async def mqtt_subscriber_status() -> JSONResponse:
        """M20.14.3 — read-only status of the inbound MQTT event-bus subscriber.

        When the subscriber is running in THIS process (subconscious co-hosted
        with the WebUI), reports the live snapshot: configured topics, the
        per-source throttle window, lifetime counters, and the last few events
        per topic pattern. When no subscriber is live (WebUI running standalone,
        or REACHY_MQTT_SUB_TOPICS unset), degrades to reporting the configured
        env so callers can still see what *would* be subscribed.

        The full WebUI tab (topics + per-topic event log rendered in HTML) is a
        follow-up; this JSON endpoint is the read-only surface for M20.14.3.
        """
        import os as _os
        from reachy_subconscious_expression_app.notifications.mqtt_sub import (
            active_subscriber,
            parse_topic_map,
            ADAPTERS,
            sub_host,
            sub_throttle_s,
        )
        sub = active_subscriber()
        if sub is not None:
            return JSONResponse({"running": True, **sub.status()})
        # Degraded: no live subscriber in this process. Report config only.
        topic_map = parse_topic_map(_os.environ.get("REACHY_MQTT_SUB_TOPICS"))
        return JSONResponse({
            "running": False,
            "connected": False,
            "host": sub_host(),
            "throttle_s": sub_throttle_s(),
            "topics": [
                {"pattern": pat, "adapter": adapter}
                for pat, adapter in topic_map.items()
            ],
            "adapters_available": sorted(ADAPTERS.keys()),
            "counts": {},
            "recent": {},
            "note": (
                "No subscriber running in this process. If the subconscious is "
                "a separate process, its subscriber's live counters are not "
                "visible here; this reflects REACHY_MQTT_SUB_TOPICS only."
            ),
        })

    @app.post("/pre_prompts/consume", tags=["notifications"], dependencies=_FAMILY)
    async def pre_prompts_consume() -> JSONResponse:
        """Conv-app side of the M21.5 silent-signal pattern: read + clear any
        pending pre-prompt entries (silent low/medium notifications that should
        surface as context in the next conversation rather than as TTS).

        DESTRUCTIVE: returns the entries AND removes them from the file in one
        call, so the conv app can poll on session start without double-consuming.
        Returns `{count, entries, prompt_block}` — prompt_block is a formatted
        string ready to splice into a system prompt."""
        from reachy_subconscious_expression_app.notifications import (
            consume_pre_prompt, format_pre_prompt_block,
        )
        entries = consume_pre_prompt()
        return JSONResponse({
            "count": len(entries),
            "entries": entries,
            "prompt_block": format_pre_prompt_block(entries) if entries else "",
        })

    @app.post("/notify/mark_delivered", tags=["notifications"], dependencies=_FAMILY,
              responses={404: _ERR_404})
    async def notify_mark_delivered(id: str = Form(...)) -> JSONResponse:
        """M20 — let the subconscious mark a notification as delivered after it
        speaks it. Idempotent; returns false if id already delivered or missing.
        Auto-ACKs non-urgent ones; urgent (high/critical) still need
        `/notify/ack` to fully clear."""
        from reachy_subconscious_expression_app.notifications import default_queue
        changed = default_queue().mark_delivered(id)
        return JSONResponse({"ok": True, "changed": changed})

    @app.post("/notify/ack", tags=["notifications"], dependencies=_FAMILY,
              responses={404: _ERR_404})
    async def notify_ack(id: str = Form(...)) -> JSONResponse:
        """M21 — explicit acknowledgment for urgent notifications. The LLM
        (via the `mark_notification_delivered` tool) or the user calls this
        once the urgent notification has been acted on; the subconscious
        will stop re-announcing it on subsequent idle ticks."""
        from reachy_subconscious_expression_app.notifications import default_queue
        changed = default_queue().mark_acknowledged(id)
        return JSONResponse({"ok": True, "acknowledged": changed})

    # ---- M21 fix — snooze routes (pragmatic dismissal without full ACK) -----
    #
    # `/notify/snooze/{id}` hides one notification from peek_due_for_announce
    # for the snooze window (default 1h). `/notify/snooze_all` silences every
    # pending/unACKed notification for the window (default 30min).
    # File-backed at `/tmp/reachy-notify-snooze.json`; entries expire
    # automatically (filtered on every read).

    @app.post("/notify/snooze/{id}", tags=["notifications"], dependencies=_FAMILY,
              responses={422: _ERR_400})
    async def notify_snooze(
        id: str,
        req: _SnoozeRequest = Body(default_factory=_SnoozeRequest),
    ) -> JSONResponse:
        """M21 fix — snooze a single notification id for `seconds` (default
        1h). Snoozed ids are filtered from `peek_due_for_announce` until the
        snooze_until epoch passes."""
        from datetime import datetime, timezone
        from reachy_subconscious_expression_app.notifications import (
            DEFAULT_SNOOZE_S, snooze_notification,
        )
        seconds = req.seconds if req.seconds is not None else DEFAULT_SNOOZE_S
        until = snooze_notification(id, seconds=seconds)
        return JSONResponse({
            "ok": True,
            "id": id,
            "snooze_until": until,
            "snooze_until_iso": datetime.fromtimestamp(until, tz=timezone.utc).isoformat(),
            "seconds": seconds,
        })

    @app.post("/notify/snooze_all", tags=["notifications"], dependencies=_FAMILY,
              responses={422: _ERR_400})
    async def notify_snooze_all(
        req: _SnoozeRequest = Body(default_factory=_SnoozeRequest),
    ) -> JSONResponse:
        """M21 fix — snooze every currently-due notification for `seconds`
        (default 30min). Returns `{snoozed: count, until: iso}`."""
        from datetime import datetime, timezone
        from reachy_subconscious_expression_app.notifications import (
            DEFAULT_SNOOZE_ALL_S, snooze_all_pending,
        )
        seconds = req.seconds if req.seconds is not None else DEFAULT_SNOOZE_ALL_S
        count, until = snooze_all_pending(seconds=seconds)
        return JSONResponse({
            "ok": True,
            "snoozed": count,
            "until": until,
            "until_iso": datetime.fromtimestamp(until, tz=timezone.utc).isoformat(),
            "seconds": seconds,
        })

    # ---- M20.8 — quiet-mode routes ------------------------------------------

    @app.post("/notify/quiet", tags=["notifications"], dependencies=_FAMILY,
              responses={400: _ERR_400, 422: _ERR_400})
    async def notify_quiet_enable(
        req: _QuietRequest = Body(default_factory=_QuietRequest),
    ) -> JSONResponse:
        """M20.8 — enable/extend quiet mode. Body `{seconds?: int}`. Defaults
        to DEFAULT_QUIET_WINDOW_S (1800 = 30 min) when `seconds` is omitted or
        the body is empty. Quiet mode causes the drainer to skip non-critical
        notifications + batch them into one summary announcement when the
        window expires.

        Critical urgency still drains during quiet (bypasses quiet batching).
        Spoken delivery still requires Announcement TTS (master gate).

        M49.1 — `req` is bound through `QuietRequest` so the requestBody schema
        lands in `components/schemas`. `seconds` is constrained to `>= 1` via
        the model; invalid values surface as 422 from the schema layer.
        """
        from reachy_subconscious_expression_app.behaviours.auto_quiet import record_quiet_source
        from reachy_subconscious_expression_app.notifications import (
            DEFAULT_QUIET_WINDOW_S, set_quiet_window,
        )
        seconds = req.seconds if req.seconds is not None else DEFAULT_QUIET_WINDOW_S
        set_quiet_window(seconds)
        # M50.2 — stamp source="manual" so the auto-quiet controller honors
        # its cooldown and the WebUI can label this window as user-toggled.
        record_quiet_source("manual")
        payload = _quiet_status_payload()
        payload["ok"] = True
        return JSONResponse(payload)

    @app.delete("/notify/quiet", tags=["notifications"], dependencies=_FAMILY)
    async def notify_quiet_disable() -> JSONResponse:
        """M20.8 — clear quiet mode immediately. Any non-critical notifications
        that accumulated during the window will be delivered (or batched on the
        next tick, depending on count) per the drainer's normal logic."""
        from reachy_subconscious_expression_app.behaviours.auto_quiet import record_quiet_source
        from reachy_subconscious_expression_app.notifications import clear_quiet_mode
        cleared = clear_quiet_mode()
        # M50.2 — a DELETE is also a manual action; mark the cooldown so the
        # auto-quiet controller doesn't immediately re-activate a window the
        # user just cleared.
        record_quiet_source("manual")
        payload = _quiet_status_payload()
        payload["ok"] = True
        payload["cleared"] = cleared
        return JSONResponse(payload)

    @app.get("/notify/quiet", tags=["notifications"], dependencies=_FAMILY)
    async def notify_quiet_status() -> JSONResponse:
        """M20.8 — current quiet-mode state for the WebUI countdown panel."""
        return JSONResponse(_quiet_status_payload())

    # ---- M20.9 — LLM-summarised batch toggle --------------------------------

    @app.get("/notify/batch_summary_llm", tags=["notifications"], dependencies=_FAMILY)
    async def notify_batch_summary_llm_status() -> JSONResponse:
        """M20.9 — current state of the LLM-summarised-batch toggle."""
        return JSONResponse(_batch_summary_llm_payload())

    @app.post("/notify/batch_summary_llm", tags=["notifications"], dependencies=_FAMILY,
              responses={422: _ERR_400})
    async def notify_batch_summary_llm_set(
        req: _BatchSummaryLLMRequest,
    ) -> JSONResponse:
        """M20.9 — explicitly set the LLM-summarised-batch toggle.

        Body `{"active": true|false}` — required as of M49.1. The previous
        "no body = default to enable" behaviour silently hid intent from the
        UI (a sender that forgot the body still flipped the toggle on); a
        missing body now surfaces as 422 from the schema layer. To revert to
        the on-default, send `{"active": true}` explicitly or use DELETE.
        """
        from reachy_subconscious_expression_app.notifications import (
            set_batch_summary_llm,
        )
        set_batch_summary_llm(req.active)
        payload = _batch_summary_llm_payload()
        payload["ok"] = True
        return JSONResponse(payload)

    @app.delete("/notify/batch_summary_llm", tags=["notifications"], dependencies=_FAMILY)
    async def notify_batch_summary_llm_clear() -> JSONResponse:
        """M20.9 — revert the LLM-summarised-batch toggle to its default by
        deleting the override file."""
        from reachy_subconscious_expression_app.notifications import (
            clear_batch_summary_llm,
        )
        cleared = clear_batch_summary_llm()
        payload = _batch_summary_llm_payload()
        payload["ok"] = True
        payload["cleared"] = cleared
        return JSONResponse(payload)

    # ---- M20.10 — intro attention pool toggle --------------------------------

    @app.get("/notify/intro_pool_mode", tags=["expression"], dependencies=_FAMILY)
    async def notify_intro_pool_mode_status() -> JSONResponse:
        """M20.10 — current intro-attention-pool mode (fixed/by_source/random_pool)."""
        return JSONResponse(_intro_pool_mode_payload())

    @app.post("/notify/intro_pool_mode", tags=["expression"], dependencies=_FAMILY,
              responses={422: _ERR_400})
    async def notify_intro_pool_mode_set(
        req: _IntroPoolModeRequest,
    ) -> JSONResponse:
        """M20.10 — set the intro-attention-pool mode.

        Body `{"mode": "fixed"|"by_source"|"random_pool"}`.

        M49.1 — `mode` is constrained at the schema layer via the
        `IntroPoolModeRequest` model; invalid / missing modes surface as 422
        from FastAPI's body validation instead of a custom 400. The schema
        enumerates the valid modes so external clients catch this locally.
        """
        from reachy_subconscious_expression_app.notifications import (
            set_intro_pool_mode,
        )
        set_intro_pool_mode(req.mode)
        payload = _intro_pool_mode_payload()
        payload["ok"] = True
        return JSONResponse(payload)

    @app.delete("/notify/intro_pool_mode", tags=["expression"], dependencies=_FAMILY)
    async def notify_intro_pool_mode_clear() -> JSONResponse:
        """M20.10 — revert the intro-pool mode to its default (by_source) by
        deleting the override file."""
        from reachy_subconscious_expression_app.notifications import (
            clear_intro_pool_mode,
        )
        cleared = clear_intro_pool_mode()
        payload = _intro_pool_mode_payload()
        payload["ok"] = True
        payload["cleared"] = cleared
        return JSONResponse(payload)

    # ---------- M20: notifications API (narrator broadcast) ------------------

    @app.post("/notify/narrator", tags=["expression"], dependencies=_FAMILY)
    async def request_notify(
        title: str = Form(""),
        body: str = Form(...),
        urgency: str = Form("normal"),
        voice: str = Form(""),
    ) -> JSONResponse:
        """M22.5 — Post a narrator-style notification (announce + paired aphorism in
        a different voice). Distinct from `POST /notify` which is the HA-compatible
        M20 endpoint. Was previously also at `/notify` — moved here to resolve a
        duplicate-route collision."""
        import random
        import json as _json
        from pathlib import Path
        from reachy_subconscious_expression_app.core.queue import DesiresQueue
        from reachy_subconscious_expression_app.core.schema import MotionDesire
        from reachy_subconscious_expression_app.tts.engines import PIPER_VOICES

        primary_voice = (voice or "en_US-lessac-low").strip()
        # Pick a *different* voice for the aphorism.
        others = [v for v in PIPER_VOICES if v != primary_voice]
        aphorism_voice = random.choice(others) if others else primary_voice
        aphorism = random.choice(_APHORISMS)

        spoken = f"{title}. {body}" if title else body

        # Mix emotions + dances so notifications animate, not just sigh.
        notif_emotions = ["welcoming1", "enthusiastic1", "alert"] if urgency == "urgent" else \
                         ["welcoming1", "helpful1", "cheerful1"]
        notif_dances   = ["yeah_nod", "uh_huh_tilt", "headbanger_combo"] if urgency == "urgent" else \
                         ["simple_nod", "uh_huh_tilt", "side_glance_flick"]
        aph_emotions   = ["thoughtful1", "thoughtful2", "serenity1"]
        aph_dances     = ["pendulum_swing", "side_to_side_sway"]

        queue = DesiresQueue()
        notif_desire = MotionDesire(
            source="reaction", intent="alert" if urgency == "urgent" else "greet",
            primitives=[random.choice(notif_emotions + notif_dances)],
            intensity=0.7 if urgency == "urgent" else 0.5,
            announce_text=spoken,
            announce_engine="piper",
            announce_voice=primary_voice,
        )
        aph_desire = MotionDesire(
            source="ambient", intent="curious",
            primitives=[random.choice(aph_emotions + aph_dances)],
            intensity=0.4,
            announce_text=aphorism,
            announce_engine="piper",
            announce_voice=aphorism_voice,
        )
        queue.enqueue(notif_desire)
        queue.enqueue(aph_desire)

        # History log for the WebUI signals tab.
        # M51 — same persistent path the M20 notifications use, so the
        # narrator-history log survives Pi reboots like the rest of the queue.
        from reachy_subconscious_expression_app.notifications import DEFAULT_QUEUE_PATH
        history = DEFAULT_QUEUE_PATH
        history.parent.mkdir(parents=True, exist_ok=True)
        with history.open("a") as f:
            f.write(_json.dumps({
                "ts": time.time(),
                "title": title, "body": body, "urgency": urgency,
                "primary_voice": primary_voice,
                "aphorism": aphorism, "aphorism_voice": aphorism_voice,
                "desire_ids": [str(notif_desire.id), str(aph_desire.id)],
            }) + "\n")

        log.info("/notify queued urgency=%s primary=%r aphorism_voice=%r",
                 urgency, primary_voice, aphorism_voice)
        return JSONResponse({
            "ok": True,
            "queued": 2,
            "primary_voice": primary_voice,
            "aphorism": aphorism,
            "aphorism_voice": aphorism_voice,
        })

    # ---- M20.12 — per-notification LLM brief mode toggle --------------------
    #
    # Mirrors the M20.9 batch_summary_llm shape. When ON (default), each
    # notification's spoken text is rephrased by the expression LLM into a
    # ≤140-char brief before TTS. The drainer reads `interpret_mode_active()`
    # directly via the file-backed toggle; these routes are just the WebUI
    # affordance.

    @app.get("/notify/interpret_mode", tags=["notifications"],
             dependencies=_FAMILY)
    async def notify_interpret_mode_status() -> JSONResponse:
        """M20.12 — current state of the per-notification LLM brief-mode toggle."""
        return JSONResponse(_interpret_mode_payload())

    @app.post("/notify/interpret_mode", tags=["notifications"], dependencies=_FAMILY,
              responses={422: _ERR_400})
    async def notify_interpret_mode_set(
        req: _InterpretModeRequest,
    ) -> JSONResponse:
        """M20.12 — explicitly set the per-notification LLM brief-mode toggle.

        Body `{"active": true|false}` — required. When ON (default), each
        notification's spoken text is run through the expression LLM to
        produce a ≤140-char brief rephrase before TTS. Falls back silently to
        the original spoken_announcement on any LLM failure.
        """
        from reachy_subconscious_expression_app.notifications import (
            set_interpret_mode,
        )
        set_interpret_mode(req.active)
        payload = _interpret_mode_payload()
        payload["ok"] = True
        return JSONResponse(payload)

    @app.delete("/notify/interpret_mode", tags=["notifications"],
                dependencies=_FAMILY)
    async def notify_interpret_mode_clear() -> JSONResponse:
        """M20.12 — revert the per-notification LLM brief-mode toggle to its
        default by deleting the override file."""
        from reachy_subconscious_expression_app.notifications import (
            clear_interpret_mode,
        )
        cleared = clear_interpret_mode()
        payload = _interpret_mode_payload()
        payload["ok"] = True
        payload["cleared"] = cleared
        return JSONResponse(payload)

    # ---------- notification-expression toggle ----------------------------
    #
    # ON by default. When ON, notifications carry a body gesture; when OFF they
    # are speech-only. No motor-busy probe — the single motor owner serializes
    # gestures and guard mode already runs tts_only. Persisted; the drainer
    # re-reads it live per notification.

    @app.get("/notify/expression", tags=["notifications"],
             dependencies=_FAMILY)
    async def notify_expression_status() -> JSONResponse:
        """Current state of the notification-expression toggle."""
        from reachy_subconscious_expression_app.notifications import notify_expression

        return JSONResponse({"enabled": notify_expression.enabled()})

    @app.post("/notify/expression", tags=["notifications"], dependencies=_FAMILY,
              responses={422: _ERR_400})
    async def notify_expression_set(req: _NotifyExpressionRequest) -> JSONResponse:
        """Set the notification-expression toggle. Body ``{"enabled": true|false}``.
        OFF makes notifications speech-only (no body gesture)."""
        from reachy_subconscious_expression_app.notifications import notify_expression

        ok = notify_expression.set_enabled(req.enabled)
        return JSONResponse({"ok": ok, "enabled": req.enabled})

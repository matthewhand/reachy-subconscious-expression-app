"""M95 — Integrations tab routes (``/integrations*``).

Renders the registry generically (one severity badge per integration) and
hosts Slack's config panel. Tiering mirrors the rest of the app:

  * ``GET /integrations``          — FAMILY (the page itself; same as Settings).
  * ``POST /integrations/config``  — FAMILY (channel id / base url / enable
    toggle — plain file-backed config, not secrets).
  * ``POST /integrations/secret``  — ADMIN (token set/clear — routes through the
    M16 credentials write path, the app's highest-risk surface, just like
    ``/credentials/set``).
  * ``POST /integrations/test``    — FAMILY (fires a one-line test post using
    the ALREADY-stored token; never echoes the token).

M53 ``register(app)`` pattern: shared ``_render``/``_FAMILY``/``_ADMIN``/
``_ERR_400`` are captured from the live ``server`` module inside ``register``.
"""

from __future__ import annotations

from fastapi import Body, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse


# Secret keys the Integrations tab is allowed to write — a strict allow-list so
# this route can never be turned into a generic .env writer (that's
# /credentials' job, ADMIN-gated). M95 Slack family + M96 FTP password.
_ALLOWED_SECRET_KEYS = frozenset({"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN",
                                  "FTP_PASSWORD"})


def _masked_for_key(key: str) -> dict:
    """Masked secret descriptor for ``key`` from whichever integration owns it.
    Never returns the raw value."""
    from reachy_subconscious_expression_app.integrations import ftp, slack
    if key == "FTP_PASSWORD":
        return ftp.INSTANCE.secret_status().get(key, {})
    return slack.INSTANCE.secret_status().get(key, {})


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _FAMILY = S._FAMILY
    _ADMIN = S._ADMIN
    _ERR_400 = S._ERR_400

    @app.get("/integrations", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def integrations_tab(request: Request) -> HTMLResponse:
        """M95 — list registered integrations generically + Slack config panel.

        Render-only over facts the registry already exposes; no secret values
        are ever placed in the page (only set/length/last4 descriptors)."""
        from reachy_subconscious_expression_app.integrations import registry
        rows = registry.status_rows()
        return _render(
            request, "integrations",
            integrations=rows,
            ready_count=sum(1 for r in rows if r.get("severity") == "ready"),
            total_count=len(rows),
        )

    @app.post("/integrations/config", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def integrations_config(
        key: str = Form(...),
        enabled: str | None = Form(None),
        # Slack fields
        channel_id: str | None = Form(None),
        public_base_url: str | None = Form(None),
        post_detections: str | None = Form(None),
        detection_filter_mode: str | None = Form(None),
        detection_filter_labels: str | None = Form(None),
        # M96 FTP fields
        host: str | None = Form(None),
        port: str | None = Form(None),
        user: str | None = Form(None),
        remote_dir: str | None = Form(None),
        tls: str | None = Form(None),
    ) -> JSONResponse:
        """Write an integration's plain (non-secret) config. ``key`` selects the
        integration (``slack`` or ``ftp``); only the relevant fields are read."""
        def _to_bool(v):
            return None if v is None else str(v).strip().lower() in (
                "1", "true", "yes", "on")

        if key == "slack":
            from reachy_subconscious_expression_app.integrations import slack
            labels: list[str] | None = None
            if detection_filter_labels is not None:
                labels = [lbl.strip() for lbl in detection_filter_labels.split(",")
                          if lbl.strip()]
            cfg = slack.set_config(
                enabled=_to_bool(enabled),
                channel_id=channel_id,
                public_base_url=public_base_url,
                post_detections=_to_bool(post_detections),
                detection_filter_mode=detection_filter_mode,
                detection_filter_labels=labels,
            )
        elif key == "ftp":
            from reachy_subconscious_expression_app.integrations import ftp
            port_int: int | None = None
            if port is not None and str(port).strip():
                try:
                    port_int = int(port)
                except (TypeError, ValueError):
                    return JSONResponse(
                        {"ok": False, "error": "port must be an integer"},
                        status_code=400)
            cfg = ftp.set_config(
                enabled=_to_bool(enabled),
                host=host, port=port_int, user=user,
                remote_dir=remote_dir, tls=_to_bool(tls),
            )
        else:
            return JSONResponse(
                {"ok": False, "error": f"unknown integration {key!r}"},
                status_code=400,
            )
        return JSONResponse({"ok": True, "key": key, "config": cfg})

    @app.post("/integrations/secret", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def integrations_secret(
        key: str = Form(...),
        value: str | None = Form(None),
        action: str = Form("set"),
    ) -> JSONResponse:
        """Set/clear an integration secret token via the M16 credentials write
        path. ADMIN-tier. The stored value is NEVER returned — the response
        carries only the new masked descriptor.

        ``action`` is ``set`` (requires ``value``) or ``clear``.
        """
        if key not in _ALLOWED_SECRET_KEYS:
            return JSONResponse(
                {"ok": False, "error": f"secret key {key!r} not managed by the "
                 "Integrations tab",
                 "hint": "Use the Credentials tab for arbitrary env vars."},
                status_code=400,
            )
        from reachy_subconscious_expression_app.core.credentials import (
            is_safe_key, write_env_file,
        )
        if not is_safe_key(key):  # belt-and-braces; the allow-list already passed
            return JSONResponse(
                {"ok": False, "error": f"unsafe credential key {key!r}"},
                status_code=400,
            )
        try:
            if action == "clear":
                write_env_file({key: None})
            else:
                if not value:
                    return JSONResponse(
                        {"ok": False, "error": "value required to set a token"},
                        status_code=400,
                    )
                write_env_file({key: value})
        except ValueError as e:
            return JSONResponse(
                {"ok": False, "error": str(e),
                 "hint": "Strip newlines from the token."},
                status_code=400,
            )
        # Re-read the masked status so the UI updates without echoing the value.
        masked = _masked_for_key(key)
        return JSONResponse({
            "ok": True, "key": key, "action": action, "masked": masked,
            "note": "Stored in .env. The bot token is read at post time; no "
                    "restart needed for the integration to use it.",
        })

    # -- inbound Slack channel monitoring (read direction) -----------------

    @app.get("/integrations/slack/channels", tags=["webui"],
             dependencies=_FAMILY)
    async def slack_channels() -> JSONResponse:
        """List the Slack channels this bot can see, each tagged with its
        current monitor state + notify policy. Needs a read-scoped
        ``SLACK_BOT_TOKEN`` (channels:read + channels:history). Degrades to an
        ``ok:false`` with a hint (never raises) when the token is missing or
        lacks scope, so the UI can explain itself."""
        from reachy_subconscious_expression_app.integrations import (
            slack, slack_monitor,
        )
        mons = slack_monitor.monitors()
        token = slack._secret(slack.KEY_BOT_TOKEN)
        if not token:
            return JSONResponse({
                "ok": False, "error": "no_token", "channels": [], "monitors": mons,
                "hint": "Add a read-scoped SLACK_BOT_TOKEN (channels:read + "
                        "channels:history) on the Credentials tab.",
            })
        res = slack.SlackClient(token).list_channels()
        if not res.get("ok"):
            return JSONResponse({
                "ok": False, "error": res.get("error"), "channels": [],
                "monitors": mons,
                "hint": "Token may be missing channels:read scope, or the bot "
                        "isn't installed in the workspace.",
            })
        chans = []
        for c in res["channels"]:
            m = mons.get(c["id"])
            chans.append({**c, "monitor": m is not None,
                          "policy": (m or {}).get("policy", "all")})
        return JSONResponse({"ok": True, "channels": chans, "monitors": mons})

    @app.post("/integrations/slack/monitor", tags=["control"],
              dependencies=_FAMILY, responses={400: _ERR_400})
    async def slack_set_monitor(body: dict = Body(...)) -> JSONResponse:
        """Turn monitoring on/off for a Slack channel (+ set its notify policy).
        JSON body: ``{channel_id, monitor: bool, name?, policy?}``. ``policy`` is
        ``all`` (every new message) or ``mentions`` (only @mentions)."""
        from reachy_subconscious_expression_app.integrations import slack_monitor
        cid = str((body or {}).get("channel_id") or "").strip()
        if not cid:
            return JSONResponse({"ok": False, "error": "channel_id required"},
                                status_code=400)
        try:
            mons = slack_monitor.set_monitor(
                cid, monitor=bool(body.get("monitor")),
                name=body.get("name"), policy=body.get("policy"))
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        # Reflect "I'm relaying to the robot" on the bot's Slack status (set
        # while ≥1 channel is watched, cleared when none). Best-effort — a
        # missing users.profile:write scope must not fail the toggle.
        try:
            slack_monitor.sync_bot_status()
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse({"ok": True, "monitors": mons})

    @app.post("/integrations/test", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def integrations_test(key: str = Form(...)) -> JSONResponse:
        """Fire a one-line test via the integration's own client (Slack post /
        FTP upload). Real on the operator's click; mocked in tests. Never echoes
        the secret."""
        if key == "slack":
            from reachy_subconscious_expression_app.integrations import slack
            inst, hint = slack.INSTANCE, "Set the bot token + channel id first."
            runner = inst.send_test_message
        elif key == "ftp":
            from reachy_subconscious_expression_app.integrations import ftp
            inst = ftp.INSTANCE
            hint = "Set the host, user and FTP_PASSWORD first."
            runner = inst.send_test_upload
        else:
            return JSONResponse(
                {"ok": False, "error": f"unknown integration {key!r}"},
                status_code=400,
            )
        if not inst.is_configured():
            return JSONResponse(
                {"ok": False, "error": "not_configured", "hint": hint},
                status_code=400,
            )
        result = runner()
        ok = bool(result.get("ok"))
        return JSONResponse({"ok": ok, "key": key,
                             "error": None if ok else result.get("error")})

    @app.get("/urgent_media", tags=["control"], dependencies=_FAMILY)
    async def get_urgent_media() -> dict:
        """HA media_players + the ones paused during high/critical notifies."""
        from reachy_subconscious_expression_app.integrations import (
            ha_client, urgent_media,
        )
        configured = bool(ha_client.ha_url() and ha_client.ha_token())
        return {
            "ha_configured": configured,
            "entity_ids": urgent_media.entity_ids(),
            "players": urgent_media.list_ha_media_players() if configured else [],
        }

    @app.post("/urgent_media", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_urgent_media(body: dict) -> JSONResponse:
        """Replace the HA media_player list used for urgent-notify duck."""
        from reachy_subconscious_expression_app.integrations import urgent_media
        raw = body.get("entity_ids") if isinstance(body, dict) else None
        if raw is None:
            return JSONResponse(
                {"ok": False, "error": "expected {entity_ids: [str, ...]}"},
                status_code=400)
        if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
            return JSONResponse(
                {"ok": False, "error": "entity_ids must be a list of strings"},
                status_code=400)
        urgent_media.set_entity_ids(raw)
        return JSONResponse({
            "ok": True,
            "entity_ids": urgent_media.entity_ids(),
        })

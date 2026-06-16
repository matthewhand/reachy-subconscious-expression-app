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

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, JSONResponse


# Secret keys the Integrations tab is allowed to write — a strict allow-list so
# this route can never be turned into a generic .env writer (that's
# /credentials' job, ADMIN-gated). Both are the M95 Slack family.
_ALLOWED_SECRET_KEYS = frozenset({"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"})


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
        channel_id: str | None = Form(None),
        public_base_url: str | None = Form(None),
        enabled: str | None = Form(None),
    ) -> JSONResponse:
        """Write Slack's plain (non-secret) config: channel id, base url, enable
        toggle. ``key`` selects the integration (only ``slack`` today)."""
        if key != "slack":
            return JSONResponse(
                {"ok": False, "error": f"unknown integration {key!r}"},
                status_code=400,
            )
        from reachy_subconscious_expression_app.integrations import slack
        enabled_bool: bool | None = None
        if enabled is not None:
            enabled_bool = str(enabled).strip().lower() in ("1", "true", "yes", "on")
        cfg = slack.set_config(
            enabled=enabled_bool,
            channel_id=channel_id,
            public_base_url=public_base_url,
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
        from reachy_subconscious_expression_app.integrations import slack
        masked = slack.INSTANCE.secret_status().get(key, {})
        return JSONResponse({
            "ok": True, "key": key, "action": action, "masked": masked,
            "note": "Stored in .env. The bot token is read at post time; no "
                    "restart needed for the integration to use it.",
        })

    @app.post("/integrations/test", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def integrations_test(key: str = Form(...)) -> JSONResponse:
        """Fire a one-line test post via the integration's own client. Real on
        the operator's click; mocked in tests. Never echoes the token."""
        if key != "slack":
            return JSONResponse(
                {"ok": False, "error": f"unknown integration {key!r}"},
                status_code=400,
            )
        from reachy_subconscious_expression_app.integrations import slack
        if not slack.INSTANCE.is_configured():
            return JSONResponse(
                {"ok": False, "error": "not_configured",
                 "hint": "Set the bot token + channel id first."},
                status_code=400,
            )
        result = slack.INSTANCE.send_test_message()
        ok = bool(result.get("ok"))
        return JSONResponse({"ok": ok, "key": key,
                             "error": None if ok else result.get("error")})

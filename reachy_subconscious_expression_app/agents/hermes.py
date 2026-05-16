"""M34 — Hermes API server backend.

Wire format per the docs the user shared:

  POST /v1/runs              → { run_id, status }
  GET  /v1/runs/{run_id}/events  (text/event-stream) → SSE
  GET  /v1/runs/{run_id}         → { run_id, status, output, ... }

Auth: Bearer HERMES_API_KEY (optional during dev — we build toward the
integration without it so the UI wiring can be proven before the key
shows up in .env).

Event taxonomy (per Hermes maintainers):
  Gateway/session scope: gateway:startup, session:start, session:end,
                          session:reset
  Agent scope:           agent:start (explicitly documented)
  Stream/tool scope:     hermes.tool.progress (observed)
  Terminal:              completed | failed | cancelled

The safe interpretation: SSE for live progress, but the run-status
endpoint is authoritative for final state. Reflect that here.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import AsyncIterator

from . import Agent, AgentEvent, AgentRunHandle, TERMINAL_EVENT_TYPES


log = logging.getLogger("agents.hermes")


HERMES_URL_ENV = "HERMES_URL"
HERMES_KEY_ENV = "HERMES_API_KEY"


def _parse_timeout() -> float:
    """Parse HERMES_TIMEOUT_S env or fall back to 120s on garbage input."""
    raw = os.environ.get("HERMES_TIMEOUT_S", "120")
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("HERMES_TIMEOUT_S=%r not numeric; using 120", raw)
        return 120.0


HERMES_TIMEOUT_S = _parse_timeout()


def hermes_url() -> str | None:
    return (os.environ.get(HERMES_URL_ENV) or "").rstrip("/") or None


def hermes_key() -> str | None:
    return os.environ.get(HERMES_KEY_ENV) or None


class HermesAgent:
    """Talks to a Hermes API server. Auth-optional: we work without
    HERMES_API_KEY so the UI can be wired + tested before the secret
    is injected."""

    name = "hermes"

    def is_configured(self) -> bool:
        """We require URL only — the user explicitly said integration
        should be provable without auth, and they'll inject the key
        later. With KEY but no URL, we still report False (no endpoint)."""
        return bool(hermes_url())

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        key = hermes_key()
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h

    async def submit(self, *, input: str, session_id: str | None = None) -> AgentRunHandle:
        url = hermes_url()
        if not url:
            raise RuntimeError(
                f"{HERMES_URL_ENV} not set; add HERMES_URL=http://10.0.0.30 "
                "(and optionally HERMES_API_KEY) to .env and restart"
            )
        try:
            import httpx
        except Exception as e:
            raise RuntimeError(f"httpx not installed: {e}") from e

        payload: dict = {"input": input}
        if session_id:
            payload["session_id"] = session_id

        log.info("submitting Hermes run (input %d chars, session=%s)",
                 len(input), session_id)
        async with httpx.AsyncClient(timeout=HERMES_TIMEOUT_S) as client:
            r = await client.post(f"{url}/v1/runs", headers=self._headers(),
                                   json=payload)
            r.raise_for_status()
            data = r.json()

        run_id = data.get("run_id") or data.get("id")
        if not run_id:
            raise RuntimeError(f"Hermes response missing run_id: {data!r}")
        return AgentRunHandle(
            run_id=run_id, agent_name=self.name,
            submitted_at=time.time(),
            initial_status=data.get("status") or "running",
        )

    async def events(self, run_id: str) -> AsyncIterator[AgentEvent]:
        """Async generator yielding SSE events. Closes on stream-drop;
        caller is responsible for calling .final() to confirm terminal state."""
        url = hermes_url()
        if not url:
            log.warning("HermesAgent.events called with HERMES_URL unset; "
                        "stream will be empty. Caller should still call .final().")
            return
        import httpx

        headers = {**self._headers(), "Accept": "text/event-stream"}
        endpoint = f"{url}/v1/runs/{run_id}/events"
        log.info("opening SSE stream: %s", endpoint)
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("GET", endpoint, headers=headers) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    log.warning("SSE stream HTTP %d: %s",
                                resp.status_code, body[:200])
                    return
                async for event in _parse_sse(resp.aiter_lines()):
                    yield event

    async def final(self, run_id: str) -> dict:
        """Authoritative final-state lookup. The user's spec is clear:
        treat THIS as the source of truth, not the SSE stream."""
        url = hermes_url()
        if not url:
            return {"run_id": run_id, "status": "unknown",
                    "error": "HERMES_URL not configured"}
        import httpx
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(f"{url}/v1/runs/{run_id}",
                                  headers=self._headers())
            r.raise_for_status()
            return r.json()


# ---- SSE parsing --------------------------------------------------------


async def _parse_sse(lines) -> AsyncIterator[AgentEvent]:
    """Minimal SSE parser. SSE messages are blocks of `field: value` lines
    separated by blank lines; we care about `event:` and `data:` fields.

    Per the user-provided taxonomy, event names can include
    `agent:start`, `hermes.tool.progress`, plus the terminal trio
    (completed/failed/cancelled). We pass through whatever event name
    arrives; the completion handler matches against TERMINAL_EVENT_TYPES.
    """
    event_type = "message"   # SSE default
    data_lines: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            # Dispatch the buffered event
            data_str = "\n".join(data_lines)
            payload: dict = {}
            if data_str:
                try:
                    payload = json.loads(data_str)
                except Exception:
                    payload = {"raw": data_str}
            yield AgentEvent(event_type=event_type, data=payload)
            event_type = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            # SSE comment / heartbeat; ignore
            continue
        if line.startswith("event:"):
            event_type = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].lstrip())
        # other fields (id:, retry:) intentionally ignored

"""M34 — Hermes API server backend (Multi-instance support).

Wire format:
  POST /v1/runs              → { run_id, status }
  GET  /v1/runs/{run_id}/events  (text/event-stream) → SSE
  GET  /v1/runs/{run_id}         → { run_id, status, output, ... }

Auth: Bearer HERMES_API_KEY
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
HERMES_CORE_URL_ENV = "HERMES_CORE_URL"
HERMES_CORE_KEY_ENV = "HERMES_CORE_API_KEY"
HERMES_SECONDARY_URL_ENV = "HERMES_SECONDARY_URL"
HERMES_SECONDARY_KEY_ENV = "HERMES_SECONDARY_API_KEY"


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
    return (os.environ.get(HERMES_URL_ENV) or os.environ.get("HERMES_CORE_URL") or "").rstrip("/") or None


def hermes_key() -> str | None:
    return os.environ.get(HERMES_KEY_ENV) or os.environ.get("HERMES_CORE_API_KEY") or None


class HermesAgent:
    """Talks to a Hermes API server instance."""

    def __init__(
        self,
        name: str = "hermes",
        url_env: str = HERMES_URL_ENV,
        key_env: str = HERMES_KEY_ENV,
        description: str = "",
    ) -> None:
        self.name = name
        self.url_env = url_env
        self.key_env = key_env
        self.description = description

    def url(self) -> str | None:
        val = os.environ.get(self.url_env)
        return (val or "").rstrip("/") or None

    def key(self) -> str | None:
        return os.environ.get(self.key_env) or None

    def is_configured(self) -> bool:
        return bool(self.url())

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        k = self.key()
        if k:
            h["Authorization"] = f"Bearer {k}"
        return h

    async def submit(self, *, input: str, session_id: str | None = None) -> AgentRunHandle:
        endpoint = self.url()
        if not endpoint:
            raise RuntimeError(
                f"{self.url_env} not set; configure in .env and restart"
            )
        try:
            import httpx
        except Exception as e:
            raise RuntimeError(f"httpx not installed: {e}") from e

        payload: dict = {"input": input}
        if session_id:
            payload["session_id"] = session_id

        log.info("[%s] submitting Hermes run (input %d chars, session=%s)",
                 self.name, len(input), session_id)
        async with httpx.AsyncClient(timeout=HERMES_TIMEOUT_S) as client:
            r = await client.post(f"{endpoint}/v1/runs", headers=self._headers(),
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
        endpoint = self.url()
        if not endpoint:
            log.warning("[%s] HermesAgent.events called with endpoint unset", self.name)
            return
        import httpx

        headers = {**self._headers(), "Accept": "text/event-stream"}
        url = f"{endpoint}/v1/runs/{run_id}/events"
        log.info("[%s] opening SSE stream: %s", self.name, url)
        try:
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        log.warning("[%s] SSE stream HTTP %d: %s",
                                    self.name, resp.status_code, body[:200])
                        return
                    try:
                        async for event in _parse_sse(resp.aiter_lines()):
                            yield event
                    except Exception:
                        log.debug("[%s] SSE stream closed for run %s", self.name, run_id)
        except Exception:
            log.debug("[%s] SSE connection ended for run %s", self.name, run_id)

    async def final(self, run_id: str) -> dict:
        endpoint = self.url()
        if not endpoint:
            return {"run_id": run_id, "status": "unknown",
                    "error": f"{self.url_env} not configured"}
        import httpx
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(f"{endpoint}/v1/runs/{run_id}",
                                  headers=self._headers())
            r.raise_for_status()
            return r.json()


# ---- SSE parsing --------------------------------------------------------


async def _parse_sse(lines) -> AsyncIterator[AgentEvent]:
    event_type = "message"
    data_lines: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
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
            continue
        if line.startswith("event:"):
            event_type = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].lstrip())

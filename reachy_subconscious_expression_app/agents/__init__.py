"""M34 — Pluggable background AI agents.

Lets the conv app fire async, longer-running AI tasks to an external
service ("agent") without blocking the realtime conversation. When the
agent completes, the result either:
  - injects as a system message into the live conv session (if active), or
  - enqueues as a notification (M20) so the subconscious announces it.

Today's backends:
  - "none"    — null pattern; always available; submit() raises
  - "hermes"  — talks to a Hermes API server (10.0.0.30 in the user's net)

Both implement the same `Agent` Protocol. The registry picks the
configured-and-enabled one. "Configured" comes from env vars; "enabled"
is a UI toggle the user can flip independently (so they can disable a
configured agent without ripping env vars out, and configure an agent
without auto-activating it).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol, runtime_checkable


log = logging.getLogger("agents")


@dataclass
class AgentRunHandle:
    """Returned by `Agent.submit()`. The completion handler iterates `events()`
    and reconciles with `final()` if the stream drops."""
    run_id: str
    agent_name: str
    submitted_at: float
    initial_status: str = "running"


@dataclass
class AgentEvent:
    """One SSE-style event from an in-flight run. `event_type` is the named
    Hermes/agent event (e.g. "agent:start", "hermes.tool.progress",
    "completed", "failed", "cancelled"); `data` is the parsed JSON payload."""
    event_type: str
    data: dict = field(default_factory=dict)


# Terminal event types per the Hermes docs the user shared. Treat any
# of these as run-complete; the completion handler then calls .final()
# for authoritative state.
TERMINAL_EVENT_TYPES = frozenset({"completed", "failed", "cancelled"})


@runtime_checkable
class Agent(Protocol):
    """Stable contract every backend implements."""

    name: str

    def is_configured(self) -> bool:
        """True iff the user's env has the secrets/URL needed.

        Configuration ALONE does not enable the agent — see
        `AgentRegistry.is_enabled`. But: if configured, default
        enabled-state is True (user opts OUT, not in).
        """
        ...

    async def submit(self, *, input: str, session_id: str | None = None) -> AgentRunHandle:
        """Kick off a run. Non-blocking — returns the handle once the run
        is accepted. Subsequent events arrive via events()."""
        ...

    async def events(self, run_id: str) -> AsyncIterator[AgentEvent]:
        """Async iterator of SSE events. Yields TERMINAL_EVENT_TYPES on
        run completion; closes on stream-drop. The caller should call
        `final()` on terminal-or-drop to get authoritative state.

        NOTE: per the Hermes maintainers, SSE event names are not
        strictly stable — tool lifecycle events in particular may be
        missing on some paths. Use SSE for live progress, NOT for
        completion correctness.
        """
        ...

    async def final(self, run_id: str) -> dict:
        """Authoritative run-status lookup. Returns the final
        `{run_id, status, output, error?}` — used when the SSE stream
        drops OR after a terminal SSE event lands."""
        ...


# ---- the null pattern: "none" --------------------------------------------


class NoAgent:
    name = "none"

    def is_configured(self) -> bool:
        return True   # the "none" backend is always configured (trivially)

    async def submit(self, *, input: str, session_id: str | None = None) -> AgentRunHandle:
        raise RuntimeError(
            "agent 'none' is selected — no backend will fire. "
            "Pick a different agent in the WebUI or set HERMES_URL."
        )

    async def events(self, run_id: str):
        raise RuntimeError("NoAgent has no events")
        yield  # for the type checker; unreachable

    async def final(self, run_id: str) -> dict:
        raise RuntimeError("NoAgent has no runs")


# Registry + selector live in agents.registry to keep this file small.
# Hermes implementation in agents.hermes.

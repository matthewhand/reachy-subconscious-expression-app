"""M34 — Drive an agent run to completion, then route the result.

A run goes:

  submit() → run_id    [returns immediately]
       │
       ├── open events() SSE       (live progress in the WebUI)
       │   ├── progress events (hermes.tool.progress, etc.) — log + UI tick
       │   └── terminal event (completed/failed/cancelled) — break, then…
       │
       └── final(run_id)           [AUTHORITATIVE final state]
           │
           ├── status == 'completed' → route:
           │   ├── if conv-app is active → inject as system note
           │   └── else                  → enqueue as M20 notification
           │
           └── status != 'completed' → log + (optionally) tell the user
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import Agent, AgentEvent, AgentRunHandle, TERMINAL_EVENT_TYPES
from ..state_paths import persistent_path as _persistent_path


log = logging.getLogger("agents.completion")

# Best-effort flag the conv app drops to signal "I'm alive right now".
# When present + recent, route to-LLM-inject. Otherwise, route to /notify.
# Ephemeral — recreated every conv-app start — so it stays on /tmp tmpfs.
CONV_ALIVE_FILE = Path("/tmp/reachy-conv-alive")
CONV_ALIVE_MAX_AGE_S = 30.0

# M51 — conv-app's inbound system-note inbox. Carries pending messages
# from completion_handler runs that finished while the conv app was alive;
# losing this on a reboot drops queued context, so it persists.
# Env REACHY_CONV_INJECT_FILE wins for test isolation.
CONV_INJECT_FILE = _persistent_path("REACHY_CONV_INJECT_FILE", "conv-inject.jsonl")


def conv_app_is_active() -> bool:
    """True if the conv app has written its heartbeat in the last 30 s."""
    if not CONV_ALIVE_FILE.exists():
        return False
    try:
        age = time.time() - CONV_ALIVE_FILE.stat().st_mtime
    except Exception:
        return False
    return age <= CONV_ALIVE_MAX_AGE_S


@dataclass
class RunReport:
    """What the completion handler returns after driving a run end-to-end."""
    run_id: str
    agent: str
    succeeded: bool
    routed_via: str           # "llm_inject" | "notification" | "dropped"
    final_status: str
    output_chars: int = 0
    events_seen: int = 0
    sse_terminal_received: bool = False
    error: str | None = None
    duration_s: float = 0.0


async def drive_to_completion(
    agent: Agent,
    handle: AgentRunHandle,
    *,
    sse_timeout_s: float = 600.0,
    on_event: callable | None = None,
) -> RunReport:
    """End-to-end driver. `on_event` (sync callable) is fired for each
    parsed AgentEvent — used by the UI for live progress."""
    t0 = time.time()
    events_seen = 0
    sse_terminal = False
    try:
        async def _consume_sse():
            nonlocal events_seen, sse_terminal
            try:
                async for ev in agent.events(handle.run_id):
                    events_seen += 1
                    if on_event:
                        try:
                            on_event(ev)
                        except Exception:
                            log.exception("on_event raised; continuing")
                    if ev.event_type in TERMINAL_EVENT_TYPES:
                        sse_terminal = True
                        return
            except Exception as e:
                log.warning("SSE stream dropped for run %s: %s",
                            handle.run_id, e)

        await asyncio.wait_for(_consume_sse(), timeout=sse_timeout_s)
    except asyncio.TimeoutError:
        log.warning("SSE stream timed out at %.1fs for run %s",
                    sse_timeout_s, handle.run_id)

    # ALWAYS reconcile with the authoritative endpoint, per the spec.
    final = await agent.final(handle.run_id)
    status = final.get("status") or "unknown"
    output = (final.get("output") or "").strip()
    succeeded = status == "completed"

    # Routing
    if not succeeded or not output:
        routed = "dropped"
    elif conv_app_is_active():
        routed = "llm_inject"
        _inject_into_live_conv(output)
    else:
        routed = "notification"
        _enqueue_as_notification(output, agent_name=agent.name)

    return RunReport(
        run_id=handle.run_id,
        agent=agent.name,
        succeeded=succeeded,
        routed_via=routed,
        final_status=status,
        output_chars=len(output),
        events_seen=events_seen,
        sse_terminal_received=sse_terminal,
        error=final.get("error"),
        duration_s=time.time() - t0,
    )


# ---- routing -------------------------------------------------------------


def _inject_into_live_conv(text: str, *, role: str = "system") -> None:
    """Drop a note for the live conv app to pick up. The conv app side tails
    this file and injects each line into the realtime session.

    ``role`` (M71) selects how the conv side should treat the line:
      * ``"system"`` (default) — passive context note, no LLM response forced.
        This is the agent-completion routing behaviour (M34) and is preserved.
      * ``"user"`` — a turn spoken *as the user*, so the realtime LLM
        processes it and responds. This is what the M71 WebUI "send text"
        button writes so an operator can drive a query without speaking.
        The realtime backends support this via
        ``conversation.item.create(role="user", input_text=...)`` followed by
        a ``create_response`` — see report: the conv-side tail consumer must
        honour ``role:"user"`` for this to fire a live response end-to-end.

    Concurrent writers (multiple completion_handler coroutines today; the
    M48.2 drainer soon) could interleave bytes within a JSONL line if we
    just opened in append mode. We hold an fcntl.flock(LOCK_EX) across
    open → write → flush → close so each line lands atomically. On
    platforms without fcntl (Windows), we fall back to the plain append —
    this file is only consumed on Linux."""
    inj = CONV_INJECT_FILE
    inj.parent.mkdir(parents=True, exist_ok=True)
    import json as _json
    line = _json.dumps({"role": str(role), "content": text, "ts": time.time()})
    try:
        import fcntl as _fcntl
    except ImportError:
        _fcntl = None
    f = inj.open("a")
    try:
        if _fcntl is not None:
            _fcntl.flock(f, _fcntl.LOCK_EX)
        try:
            f.write(line + "\n")
            f.flush()
        finally:
            if _fcntl is not None:
                try:
                    _fcntl.flock(f, _fcntl.LOCK_UN)
                except Exception:
                    pass
    finally:
        f.close()
    log.info("injected %d-char %s-role note into live conv", len(text), role)


def _enqueue_as_notification(text: str, *, agent_name: str) -> None:
    """Use the existing M20 notification queue. The subconscious will
    classify + speak it when the robot is idle."""
    from ..notifications import NotificationRequest, default_queue
    req = NotificationRequest(
        message=text,
        title=f"From agent ({agent_name})",
        source=f"agent:{agent_name}",
    )
    item = default_queue().enqueue(req)
    log.info("agent output enqueued as notification id=%s", item.id[:8])

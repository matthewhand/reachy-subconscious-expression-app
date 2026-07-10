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
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import Agent, AgentEvent, AgentRunHandle, TERMINAL_EVENT_TYPES
from ..core.state_paths import persistent_path as _persistent_path


log = logging.getLogger("agents.completion")

# Best-effort flag the conv app drops to signal "I'm alive right now".
# When present + recent, route to-LLM-inject. Otherwise, route to /notify.
# Ephemeral — recreated every conv-app start — so it stays on tmpfs.
# Tests monkeypatch this name; env REACHY_CONV_ALIVE_FILE overrides default.
from ..core.ephemeral_paths import path_for as _ephemeral_path_for  # noqa: E402

CONV_ALIVE_FILE = _ephemeral_path_for("conv_alive")
CONV_ALIVE_MAX_AGE_S = 30.0

# M51 — conv-app's inbound system-note inbox. Carries pending messages
# from completion_handler runs that finished while the conv app was alive;
# losing this on a reboot drops queued context, so it persists.
# Env REACHY_CONV_INJECT_FILE wins for test isolation.
CONV_INJECT_FILE = _persistent_path("REACHY_CONV_INJECT_FILE", "conv-inject.jsonl")

# M24 (bug12) — bound the inject inbox. The folded conv session now runs a
# real consumer (conscious/conv_inject.py — M20 close-out) that drains the
# file while a conversation is live, but with no conversation running nothing
# reads it, so the append-only inbox would otherwise grow without limit on
# the SD card, ~KB per agent-completion / /simulate/text submission. After
# every append we front-trim to the last N lines (oldest dropped, newest
# always kept) while still holding the same fcntl.flock(LOCK_EX), so the cap
# is consistent across concurrent writers and the per-line atomicity contract
# is unchanged.
#
# REACHY_CONV_INJECT_MAX_LINES tunes the cap; <= 0 disables trimming (the
# legacy unbounded behaviour, for an operator who has wired up a real
# consumer). A malformed value falls back to the default rather than crashing.
_CONV_INJECT_MAX_LINES_DEFAULT = 100


def _conv_inject_max_lines() -> int:
    """Read REACHY_CONV_INJECT_MAX_LINES live (so tests/ops can change it
    without reimporting). Malformed -> default; <= 0 -> 0 (no trimming)."""
    raw = os.environ.get("REACHY_CONV_INJECT_MAX_LINES")
    if raw is None or raw.strip() == "":
        return _CONV_INJECT_MAX_LINES_DEFAULT
    try:
        n = int(raw)
    except (TypeError, ValueError):
        log.warning("bad REACHY_CONV_INJECT_MAX_LINES=%r; using default %d",
                    raw, _CONV_INJECT_MAX_LINES_DEFAULT)
        return _CONV_INJECT_MAX_LINES_DEFAULT
    return max(n, 0)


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
        a ``response.create`` — the conv-side tail consumer
        (``conscious/conv_inject.py``, M20) honours ``role:"user"`` so this
        fires a live response end-to-end.

    Concurrent writers (multiple completion_handler coroutines today; the
    M48.2 drainer soon) could interleave bytes within a JSONL line if we
    just opened in append mode. We hold an fcntl.flock(LOCK_EX) across
    open → write → flush → (trim) → close so each line lands atomically. On
    platforms without fcntl (Windows), we fall back to the plain append —
    this file is only consumed on Linux.

    M24 (bug12): after appending we front-trim the file to the last
    ``_conv_inject_max_lines()`` lines *while still holding the lock*, so a
    backlog written while no conversation is live (the M20 reader only drains
    during a session) can't grow it without bound on the SD card. The newest
    line is always kept; only the oldest are dropped. The trim is in-place on
    the same locked descriptor, so other processes still see one consistent
    file and the per-line atomicity contract is unchanged."""
    inj = CONV_INJECT_FILE
    inj.parent.mkdir(parents=True, exist_ok=True)
    import json as _json
    line = _json.dumps({"role": str(role), "content": text, "ts": time.time()})
    try:
        import fcntl as _fcntl
    except ImportError:
        _fcntl = None
    # "a+" (not "a") so the SAME locked descriptor can read the file back and
    # rewrite it for the trim without dropping the lock. Appends still always
    # land at EOF regardless of the read offset.
    f = inj.open("a+")
    try:
        if _fcntl is not None:
            _fcntl.flock(f, _fcntl.LOCK_EX)
        try:
            f.write(line + "\n")
            f.flush()
            _trim_inject_file_locked(f, _conv_inject_max_lines())
        finally:
            if _fcntl is not None:
                try:
                    _fcntl.flock(f, _fcntl.LOCK_UN)
                except Exception:
                    pass
    finally:
        f.close()
    log.info("injected %d-char %s-role note into live conv", len(text), role)


def _trim_inject_file_locked(f, max_lines: int) -> None:
    """Front-trim the open inject file to its last ``max_lines`` lines.

    MUST be called with ``fcntl.flock(LOCK_EX)`` already held on ``f`` (opened
    in a read+append mode such as ``"a+"``). Reads the whole file from offset 0
    and, only if it exceeds the cap, rewrites it in place to the trailing
    ``max_lines`` lines — oldest dropped, newest kept. Doing this under the same
    lock means no other process can append between the read and the rewrite, so
    the cap is exact and no line is ever lost or duplicated.

    ``max_lines <= 0`` disables trimming (legacy unbounded behaviour). Any I/O
    error is swallowed: failing to trim must never break the (already
    committed) append, and the next append will retry the trim."""
    if max_lines <= 0:
        return
    try:
        f.seek(0)
        lines = f.read().splitlines()
        if len(lines) <= max_lines:
            return
        kept = lines[-max_lines:]
        f.seek(0)
        f.truncate()
        f.write("\n".join(kept) + "\n")
        f.flush()
    except Exception:
        log.debug("conv-inject trim failed (non-fatal)", exc_info=True)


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

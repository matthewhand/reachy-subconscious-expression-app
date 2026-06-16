"""M17 — Cold-start primitive preload.

When enabled (default ON), the conv-thread's system prompt is appended with
a short preamble listing the available dance + emotion primitives at session
start. This saves the LLM a round-trip — instead of needing to call
list_dances() / list_emotions() before its first useful response, the
information is already in context.

Tradeoff: ~50-100 lines of system prompt vs. one fewer tool call. Most
realtime LLMs prefer the preloaded path for response latency.

Toggle: REACHY_COLD_START_PRELOAD env (default "1"); set to "0" to skip
and have the LLM lazily call the list tools instead.
"""

from __future__ import annotations

import logging
import os
from typing import Iterable


log = logging.getLogger("cold_start")


def is_enabled() -> bool:
    return os.environ.get("REACHY_COLD_START_PRELOAD", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def cold_start_preamble() -> str:
    """Return a short addendum the conv-thread appends to its system prompt
    at session start. Empty string if disabled OR if the registry can't be
    loaded (e.g. in a test env with no primitives)."""
    if not is_enabled():
        return ""
    try:
        from ..expression.primitives import default_registry
        reg = default_registry()
        dances = sorted(reg.list_dances_payload(), key=lambda d: d["name"])
        emotions = sorted(reg.list_emotions_payload(), key=lambda e: e["name"])
    except Exception as e:
        log.warning("cold-start preamble skipped: registry unloadable: %s", e)
        return ""

    if not dances and not emotions:
        return ""

    parts: list[str] = [
        "",
        "## Body primitive vocabulary (cold-start preload)",
        "",
        "You can name any of these directly when calling desire_dance(name) "
        "or desire_emotion(name). You don't need to call list_dances() or "
        "list_emotions() first — the catalog is here.",
        "",
    ]
    if dances:
        parts.append(f"**Dances ({len(dances)}):**")
        parts.append(_format_primitive_list(dances))
        parts.append("")
    if emotions:
        parts.append(f"**Emotions ({len(emotions)}):**")
        parts.append(_format_primitive_list(emotions))

    return "\n".join(parts).rstrip() + "\n"


def _format_primitive_list(items: Iterable[dict]) -> str:
    """Render `[{name, description}, ...]` as a compact, LLM-friendly list."""
    lines = []
    for item in items:
        name = item.get("name", "?")
        desc = (item.get("description") or "").strip()
        # Truncate descriptions to keep the preamble bounded
        if len(desc) > 120:
            desc = desc[:117] + "…"
        if desc:
            lines.append(f"- `{name}` — {desc}")
        else:
            lines.append(f"- `{name}`")
    return "\n".join(lines)

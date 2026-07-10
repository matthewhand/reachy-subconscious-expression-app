"""D3 — count which Hermes delegation tool the model picks in practice.

Both ``delegate_to_agent`` (blocking) and ``submit_agent_task`` (async) remain
installed. Operators/devs can read cumulative counts without grepping logs:

  ~/.local/state/reachy/agent-tool-usage.json

  {
    "blocking": 3,
    "async": 12,
    "updated_at": 1719...
  }

Env override of path: ``REACHY_AGENT_TOOL_USAGE_FILE``.
Does not change tool behaviour — observation only until consolidation.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from ..core.state_paths import persistent_path

log = logging.getLogger("agent_tool_usage")

USAGE_FILE: Path = persistent_path(
    "REACHY_AGENT_TOOL_USAGE_FILE", "agent-tool-usage.json"
)

_VALID = frozenset({"blocking", "async"})


def record(path: str) -> None:
    """Increment the counter for ``blocking`` or ``async``. Best-effort."""
    key = str(path or "").strip().lower()
    if key not in _VALID:
        return
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = _read()
        data[key] = int(data.get(key) or 0) + 1
        data["updated_at"] = time.time()
        tmp = USAGE_FILE.with_suffix(USAGE_FILE.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, USAGE_FILE)
    except Exception:
        log.debug("agent_tool_usage.record failed (non-fatal)", exc_info=True)


def snapshot() -> dict[str, Any]:
    """Current counters (zeros if missing). Never raises."""
    try:
        d = _read()
        return {
            "blocking": int(d.get("blocking") or 0),
            "async": int(d.get("async") or 0),
            "updated_at": d.get("updated_at"),
            "path": str(USAGE_FILE),
        }
    except Exception:
        return {"blocking": 0, "async": 0, "updated_at": None, "path": str(USAGE_FILE)}


def _read() -> dict:
    try:
        raw = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except FileNotFoundError:
        pass
    except Exception:
        log.debug("agent_tool_usage read failed", exc_info=True)
    return {"blocking": 0, "async": 0}

"""Single conversation-tool map for every chat backend.

Realtime (OpenAI Realtime SDK) and the local STT/TTS chat-completions LLM
must advertise and dispatch the **same** tools. Installers write the vendor
``core_tools`` registry once (that is what the realtime session already
reads). This catalog snapshots that registry and exports:

  * :func:`realtime_specs` — ``{type, name, description, parameters}``
  * :func:`chat_completion_specs` — ``{type, function: {name, …}}``
  * :func:`dispatch` — the same ``__call__`` both backends run

Do not maintain a second tool list for the local pipeline. After session
install, call :func:`snapshot_from_core` (ConvManager already does).
"""

from __future__ import annotations

import json
import logging
from typing import Any

log = logging.getLogger("conversation.tool_catalog")

_tools: dict[str, Any] = {}


def reset() -> None:
    """Drop the snapshot. Tests and session teardown call this."""
    _tools.clear()


def names() -> list[str]:
    """Sorted tool names currently in the catalog."""
    return sorted(_tools)


def get(name: str) -> Any | None:
    return _tools.get(name)


def register(tool: Any) -> str:
    """Register one tool object (``name`` / ``description`` / ``parameters_schema``)."""
    name = getattr(tool, "name", None)
    if isinstance(tool, dict):
        name = tool.get("name") or name
    if not isinstance(name, str) or not name:
        raise ValueError(f"tool is missing a name: {tool!r}")
    _tools[name] = tool
    return name


def snapshot_from_core() -> int:
    """Copy vendor ``ALL_TOOLS`` into the catalog.

    Returns the number of tools now in the catalog. If the vendor module is
    not importable the existing snapshot is left unchanged (0 if never filled).
    """
    core = _try_core()
    if core is None:
        return len(_tools)
    tools = getattr(core, "ALL_TOOLS", None) or {}
    _tools.clear()
    _tools.update(tools)
    log.info("conversation tool catalog snapped %d tool(s): %s", len(_tools), sorted(_tools))
    return len(_tools)


def realtime_specs() -> list[dict[str, Any]]:
    """Specs for a Realtime session ``tools=`` array."""
    return [_to_realtime_spec(name, tool) for name, tool in _iter_tools()]


def chat_completion_specs() -> list[dict[str, Any]]:
    """Specs for ``chat.completions.create(tools=)``. Same names as realtime."""
    return [_to_chat_spec(name, tool) for name, tool in _iter_tools()]


async def dispatch(name: str, args: Any = None, deps: Any = None) -> dict[str, Any]:
    """Run a catalog tool by name. Both backends must use this."""
    tool = _tools.get(name)
    if tool is None:
        return {"error": f"unknown tool: {name}"}
    kwargs = _coerce_args(args)
    try:
        result = await tool(deps, **kwargs)
    except Exception as e:
        log.exception("tool %s raised", name)
        return {"error": f"{type(e).__name__}: {e}"}
    if isinstance(result, dict):
        return result
    return {"result": result}


def _iter_tools():
    return sorted(_tools.items(), key=lambda kv: kv[0])


def _try_core():
    try:
        from reachy_mini_conversation_app.tools import core_tools as core
        return core
    except Exception:
        return None


def _coerce_args(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args or "{}")
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _raw_spec(tool: Any) -> dict[str, Any] | None:
    spec_fn = getattr(tool, "spec", None)
    if callable(spec_fn):
        try:
            spec = spec_fn()
        except Exception:
            spec = None
        if isinstance(spec, dict):
            return spec
    if isinstance(tool, dict):
        return tool
    return None


def _tool_fields(name: str, tool: Any) -> tuple[str, str, dict[str, Any]]:
    spec = _raw_spec(tool) or {}
    nested = spec.get("function") if isinstance(spec.get("function"), dict) else {}
    spec_name = spec.get("name") or nested.get("name") or getattr(tool, "name", None) or name
    desc = (
        spec.get("description")
        or nested.get("description")
        or getattr(tool, "description", None)
        or ""
    )
    params = (
        spec.get("parameters")
        or nested.get("parameters")
        or getattr(tool, "parameters_schema", None)
        or {"type": "object", "properties": {}}
    )
    if not isinstance(params, dict):
        params = {"type": "object", "properties": {}}
    return str(spec_name), str(desc), params


def _to_realtime_spec(name: str, tool: Any) -> dict[str, Any]:
    spec_name, description, parameters = _tool_fields(name, tool)
    return {
        "type": "function",
        "name": spec_name,
        "description": description,
        "parameters": parameters,
    }


def _to_chat_spec(name: str, tool: Any) -> dict[str, Any]:
    spec_name, description, parameters = _tool_fields(name, tool)
    return {
        "type": "function",
        "function": {
            "name": spec_name,
            "description": description,
            "parameters": parameters,
        },
    }

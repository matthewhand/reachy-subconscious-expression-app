"""Hybrid chat-tool advertisement: hot native schemas + a compact index.

Local LLMs (LAN LiteLLM, on-device Qwen) prefill slowly when every turn
ships full JSON schemas for 37+ tools. When enabled, only a small HOT
set stays native; every other tool is one deterministic index line; the
model calls ``run_tool(name, args)`` and we dispatch to the real
implementation after schema validation.

The index is generated from the live specs (no hand-maintained copy) and
is byte-stable across turns (sorted names, sorted args) so prompt-cache
prefixes can hit.

Device scope keeps its existing tiny native list — this module does not
replace ``REACHY_DEVICE_LLM_TOOLS``. Cloud realtime stays on full native
tools unless ``REACHY_TOOL_INDEX`` is forced on.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
from typing import Any, Iterable

log = logging.getLogger("conscious.conv_tool_index")

TOOL_INDEX_ENV = "REACHY_TOOL_INDEX"
HOT_TOOLS_ENV = "REACHY_HOT_TOOLS"
DEFAULT_HOT_TOOLS = ("go_to_sleep", "silence", "set_volume_preference")
RUN_TOOL_NAME = "run_tool"
LOOKUP_TOOL_NAME = "lookup_tool"

_INDEX_HEADER = (
    "## TOOL INDEX\n"
    "To use any tool below call run_tool with name and args; these are "
    "NOT available directly. Example: run_tool with "
    'name="set_idle_sleep_time" and args={"minutes": 5}. '
    "Call lookup_tool with a name for the full schema. "
    "Native hot tools are only for mute-this-turn, speaker volume, or "
    "sleeping the robot now — not for idle timers or other settings.\n"
)

_RUN_DESCRIPTION = (
    "Run a catalog tool by name. Catalog tools below are NOT available "
    "as native functions. Example: run_tool with "
    'name="set_idle_sleep_time" and args={"minutes": 5}. '
    "Use this for any name listed in the tool index. Pass a plain "
    "catalog name and an args object — never XML tags. On invalid args "
    "the result includes the full schema so you can retry once."
)

# Advertised only. Catalog descriptions stay untouched for dispatch/lookup.
HOT_TOOL_NARROW: dict[str, str] = {
    "set_volume_preference": (
        "ONLY for speaker loudness/volume including louder, quieter, "
        "or turn it down (percent 5-100). Never use this for idle "
        "timers, sleep delay, rest time, SFX, or other settings."
    ),
    "go_to_sleep": (
        "End this conversation and put Reachy to sleep immediately. "
        "Not for idle-sleep timers, volume, or other settings."
    ),
    "silence": (
        "ONLY to mute this turn. Not a volume-preference or settings tool."
    ),
}

CATEGORY_ORDER: tuple[str, ...] = (
    "settings", "mode", "audio", "vision", "agent", "home", "other",
)

_NAMED_CATEGORY: dict[str, str] = {
    "unlock_sleep": "settings",
    "set_idle_rest_time": "settings",
    "set_idle_sleep_time": "settings",
    "set_noise_wake_return_time": "settings",
    "set_no_person_aggressive_time": "settings",
    "set_noise_wake": "settings",
    "set_wake_listening": "settings",
    "set_wake_words": "settings",
    "set_processing_scope": "settings",
    "set_think_cue": "settings",
    "set_voice_mode": "settings",
    "sleep_quiet": "settings",
    "quiet_hours": "settings",
    "report_settings": "settings",
    "set_mode": "mode",
    "get_mode": "mode",
    "audio_control": "audio",
    "silence": "audio",
    "set_volume_preference": "audio",
    "camera": "vision",
    "describe_current_expression": "vision",
    "delegate_to_agent": "agent",
    "submit_agent_task": "agent",
    "home_assistant_get_states": "home",
    "home_assistant_call_service": "home",
    "desk_ping": "home",
}

# Compact-index purpose only. Catalog descriptions stay untouched.
INDEX_PURPOSE: dict[str, str] = {
    "audio_control": (
        "SFX on/off or query; temporary volume_delta. "
        "Louder/quieter uses native set_volume_preference"
    ),
}

_CATEGORY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("set_idle_", "settings"),
    ("set_wake_", "settings"),
    ("set_noise_", "settings"),
    ("set_no_person_", "settings"),
    ("home_assistant_", "home"),
)

_LOOKUP_DESCRIPTION = (
    "Return the full schema and description for one catalog tool name."
)

RUN_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "name": RUN_TOOL_NAME,
    "description": _RUN_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string",
                     "description": "Catalog tool name."},
            "args": {"type": "object",
                     "description": "Arguments for that tool."},
        },
        "required": ["name"],
    },
}

LOOKUP_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "name": LOOKUP_TOOL_NAME,
    "description": _LOOKUP_DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string",
                     "description": "Catalog tool name."},
        },
        "required": ["name"],
    },
}


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _truthy(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


def tool_index_enabled(destination: str | None = None) -> bool:
    """Explicit ``REACHY_TOOL_INDEX`` wins; else on for lan/device, off for cloud."""
    raw = _env(TOOL_INDEX_ENV)
    if raw:
        return _truthy(raw)
    dest = (destination or "").strip().lower()
    if dest in ("lan", "device"):
        return True
    if dest == "cloud":
        return False
    try:
        from ..core.processing_scope import current
        return current() in ("lan", "device")
    except Exception:
        return False


def hot_tool_names() -> tuple[str, ...]:
    extra = _env(HOT_TOOLS_ENV)
    if extra:
        return tuple(p.strip() for p in extra.split(",") if p.strip())
    return DEFAULT_HOT_TOOLS


def spec_name(spec: Any) -> str | None:
    if spec is None:
        return None
    if isinstance(spec, dict):
        fn = spec.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            return str(fn.get("name"))
        name = spec.get("name")
        return str(name) if name else None
    name = getattr(spec, "name", None)
    return str(name) if name else None


def spec_description(spec: Any) -> str:
    if spec is None:
        return ""
    if isinstance(spec, dict):
        fn = spec.get("function")
        if isinstance(fn, dict) and "description" in fn:
            return str(fn.get("description") or "")
        return str(spec.get("description") or "")
    return str(getattr(spec, "description", "") or "")


def spec_parameters(spec: Any) -> dict[str, Any]:
    if spec is None:
        return {"type": "object", "properties": {}}
    if isinstance(spec, dict):
        fn = spec.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
            return dict(fn["parameters"])
        params = spec.get("parameters")
        if isinstance(params, dict):
            return dict(params)
        return {"type": "object", "properties": {}}
    schema = getattr(spec, "parameters_schema", None)
    if isinstance(schema, dict):
        return dict(schema)
    return {"type": "object", "properties": {}}


def full_schema(spec: Any, name: str | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "name": name or spec_name(spec) or "",
        "description": spec_description(spec),
        "parameters": spec_parameters(spec),
    }


def as_openai_tool(spec: Any) -> dict[str, Any] | None:
    name = spec_name(spec)
    if not name:
        return None
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": spec_description(spec) or "",
            "parameters": spec_parameters(spec)
            or {"type": "object", "properties": {}},
        },
    }


def _short_purpose(description: str) -> str:
    text = " ".join((description or "").strip().split())
    for sep in ".!?:":
        if sep in text:
            text = text.split(sep, 1)[0].strip()
            break
    if len(text) > 80:
        text = text[:80].rstrip()
    return text or "catalog tool"


def _arg_type(prop: Any) -> str:
    if not isinstance(prop, dict):
        return "any"
    typ = prop.get("type")
    if isinstance(typ, list) and typ:
        typ = typ[0]
    if isinstance(typ, str) and typ:
        return typ
    return "any"


def index_line(spec: Any) -> str:
    name = spec_name(spec) or "tool"
    params = spec_parameters(spec)
    props = params.get("properties") or {}
    if not isinstance(props, dict):
        props = {}
    args = ", ".join(
        f"{key}: {_arg_type(props[key])}"
        for key in sorted(props)
    )
    purpose = INDEX_PURPOSE.get(name) or _short_purpose(spec_description(spec))
    return f"{name}({args}) - {purpose}"


def tool_category(name: str) -> str:
    """Stable category for index grouping. Name tables only, no utterance match."""
    known = _NAMED_CATEGORY.get(name)
    if known:
        return known
    for prefix, cat in _CATEGORY_PREFIXES:
        if name.startswith(prefix):
            return cat
    return "other"


def _narrow_hot_spec(spec: Any, name: str) -> Any:
    ad = HOT_TOOL_NARROW.get(name)
    if not ad:
        return spec
    schema = full_schema(spec, name)
    schema["description"] = ad
    return schema


def compact_tool_index(specs: Iterable[Any], exclude: Iterable[str] = ()) -> str:
    """One line per tool, grouped by category. Byte-stable across call order."""
    skip = set(exclude or ())
    by_name: dict[str, Any] = {}
    for spec in specs or ():
        name = spec_name(spec)
        if not name or name in skip or name in by_name:
            continue
        by_name[name] = spec
    buckets: dict[str, list[str]] = {cat: [] for cat in CATEGORY_ORDER}
    for name in by_name:
        buckets[tool_category(name)].append(name)
    blocks: list[str] = []
    for cat in CATEGORY_ORDER:
        names = sorted(buckets[cat])
        if not names:
            continue
        blocks.append(f"### {cat}")
        blocks.extend(index_line(by_name[name]) for name in names)
    return "\n".join(blocks)


def inject_index(instructions: str, index_text: str) -> str:
    base = (instructions or "").rstrip()
    body = (index_text or "").rstrip()
    if not body:
        return base
    return f"{base}\n\n{_INDEX_HEADER}{body}\n"


def advertised_native_specs(
    specs: Iterable[Any],
    destination: str | None = None,
    enabled: bool | None = None,
) -> list[Any]:
    items = list(specs or ())
    if enabled is None:
        enabled = tool_index_enabled(destination=destination)
    if not enabled:
        return items
    by_name: dict[str, Any] = {}
    for spec in items:
        name = spec_name(spec)
        if name:
            by_name[name] = spec
    out: list[Any] = [dict(RUN_TOOL_SPEC)]
    for name in hot_tool_names():
        if name in by_name:
            out.append(_narrow_hot_spec(by_name[name], name))
    out.append(dict(LOOKUP_TOOL_SPEC))
    return out


def _approx_tokens(text: str) -> int:
    try:
        from ..core.processing_scope import approx_tokens
        return approx_tokens(text)
    except Exception:
        text = text or ""
        return max(len(text.split()), (len(text) + 3) // 4)


def measure_advertisement(
    specs: Iterable[Any],
    destination: str | None = "lan",
    enabled: bool | None = None,
) -> dict[str, Any]:
    items = list(specs or ())
    if enabled is None:
        enabled = tool_index_enabled(destination=destination)
    if enabled:
        native = advertised_native_specs(
            items, destination=destination, enabled=True,
        )
        exclude = set(hot_tool_names()) | {RUN_TOOL_NAME, LOOKUP_TOOL_NAME}
        index = compact_tool_index(items, exclude=exclude)
        blob = (
            json.dumps(native, separators=(",", ":"), sort_keys=True)
            + "\n" + index
        )
    else:
        native = items
        blob = json.dumps(items, separators=(",", ":"), sort_keys=True)
    return {
        "spec_bytes": len(blob.encode("utf-8")),
        "approx_tokens": _approx_tokens(blob),
        "native_tool_count": len(native),
    }


def log_prompt_budget(
    logger: logging.Logger | None = None,
    *,
    destination: str | None,
    enabled: bool,
    tools: list[Any] | None,
    instructions: str = "",
    index_text: str = "",
) -> None:
    sink = logger or log
    spec_blob = json.dumps(tools or [], separators=(",", ":"), sort_keys=True)
    spec_bytes = len(spec_blob.encode("utf-8"))
    index_bytes = len((index_text or "").encode("utf-8"))
    sink.info(
        "chat prompt budget dest=%s tool_index=%s native_tools=%d "
        "spec_bytes=%d spec_tokens=%s index_bytes=%d prompt_tokens≈%s",
        destination or "-",
        "on" if enabled else "off",
        len(tools or []),
        spec_bytes,
        _approx_tokens(spec_blob),
        index_bytes,
        _approx_tokens((instructions or "") + spec_blob + (index_text or "")),
    )


def apply_tool_index(
    tools: list[Any],
    instructions: str,
    destination: str | None = None,
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Slim advertised tools and inject the index. Device is left alone."""
    dest = (destination or "").strip().lower()
    enabled = tool_index_enabled(destination=destination)
    if dest == "device" or not enabled:
        return list(tools), instructions, {
            "enabled": False,
            "index_text": "",
        }
    exclude = set(hot_tool_names()) | {RUN_TOOL_NAME, LOOKUP_TOOL_NAME}
    index_text = compact_tool_index(tools, exclude=exclude)
    native = advertised_native_specs(tools, destination=destination, enabled=True)
    openai_tools = [t for t in (as_openai_tool(s) for s in native) if t]
    return openai_tools, inject_index(instructions, index_text), {
        "enabled": True,
        "index_text": index_text,
    }


def _catalog() -> tuple[list[Any], dict[str, Any]]:
    try:
        from reachy_mini_conversation_app.tools import core_tools as core
        specs = list(getattr(core, "ALL_TOOL_SPECS", None) or [])
        mapping = getattr(core, "ALL_TOOLS", None) or {}
    except Exception:
        return [], {}
    if not isinstance(mapping, dict):
        mapping = {}
    return specs, mapping


def _known_names(
    specs: Iterable[Any] | None = None,
    mapping: dict[str, Any] | None = None,
) -> set[str]:
    if specs is None or mapping is None:
        specs, mapping = _catalog()
    names = {spec_name(s) for s in specs if spec_name(s)}
    names.update(mapping)
    names.discard(RUN_TOOL_NAME)
    names.discard(LOOKUP_TOOL_NAME)
    return {n for n in names if n}


def find_spec(
    name: str,
    specs: Iterable[Any] | None = None,
    mapping: dict[str, Any] | None = None,
) -> Any | None:
    if specs is None or mapping is None:
        specs, mapping = _catalog()
    for spec in specs:
        if spec_name(spec) == name:
            return spec
    tool = mapping.get(name)
    if tool is None:
        return None
    spec_fn = getattr(tool, "spec", None)
    if callable(spec_fn):
        try:
            return spec_fn()
        except Exception:
            pass
    return {
        "type": "function",
        "name": name,
        "description": getattr(tool, "description", "") or "",
        "parameters": getattr(tool, "parameters_schema", None)
        or {"type": "object", "properties": {}},
    }


def tool_allowed(
    name: str,
    destination: str | None = None,
    known: set[str] | None = None,
) -> bool:
    if not name or name in (RUN_TOOL_NAME, LOOKUP_TOOL_NAME):
        return False
    dest = (destination or "").strip().lower()
    if dest == "device":
        try:
            from ..core.processing_scope import device_tool_allow_list
            return name in device_tool_allow_list()
        except Exception:
            return False
    if known is None:
        known = _known_names()
    return name in known


def _type_ok(expected: str | None, value: Any) -> bool:
    if expected in (None, "", "any"):
        return True
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "null":
        return value is None
    return True


def validate_args(schema: Any, args: Any) -> list[str]:
    if not isinstance(args, dict):
        return ["args must be an object"]
    params = schema if isinstance(schema, dict) else {}
    if "properties" not in params and isinstance(params.get("parameters"), dict):
        params = params["parameters"]
    props = params.get("properties") or {}
    if not isinstance(props, dict):
        props = {}
    required = params.get("required") or []
    errors: list[str] = []
    for key in required:
        if key not in args:
            errors.append(f"missing required argument {key}")
    for key, value in args.items():
        prop = props.get(key)
        if not isinstance(prop, dict):
            continue
        expected = prop.get("type")
        if isinstance(expected, list):
            if not any(_type_ok(t, value) for t in expected):
                errors.append(f"{key} should be {' or '.join(str(t) for t in expected)}")
        elif not _type_ok(expected, value):
            errors.append(f"{key} should be {expected}")
        choices = prop.get("enum")
        if isinstance(choices, list) and value not in choices:
            errors.append(f"{key} is not an allowed value")
    return errors


def _parse_args(args: Any) -> dict[str, Any]:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return {}
    return args if isinstance(args, dict) else {}


def recover_run_tool_call(
    name: str | None, args: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Split a leaked tool-call markup name into (name, args).

    Some local models paste XML-ish parameter tags into ``name`` and leave
    ``args`` empty, e.g.
    ``audio_control</parameter><parameter=args>{"volume_delta": -5}``.
    """
    raw = (name or "").strip()
    parsed = _parse_args(args)
    leaked = (
        "</parameter>" in raw
        or "<parameter=" in raw
    )
    if not leaked:
        return raw, parsed
    cut = raw.find("<")
    clean = raw[:cut].strip() if cut >= 0 else raw
    if not parsed:
        start = raw.find("{")
        end = raw.rfind("}")
        if 0 <= start < end:
            parsed = _parse_args(raw[start:end + 1])
    return clean, parsed


def lookup_tool_result(name: str | None, destination: str | None = None) -> dict[str, Any]:
    name = (name or "").strip()
    specs, mapping = _catalog()
    known = _known_names(specs, mapping)
    spec = find_spec(name, specs, mapping) if name else None
    if spec is None:
        return {
            "ok": False,
            "error": f"unknown tool {name}",
            "known": sorted(known),
        }
    schema = full_schema(spec, name)
    if not tool_allowed(name, destination=destination, known=known):
        return {
            "ok": False,
            "error": f"tool {name} is not available",
            "schema": schema,
        }
    return {
        "ok": True,
        "name": name,
        "description": spec_description(spec),
        "schema": schema,
        "parameters": spec_parameters(spec),
    }


async def dispatch_run_tool(
    deps: Any,
    name: str | None,
    args: Any = None,
    destination: str | None = None,
) -> dict[str, Any]:
    name, args = recover_run_tool_call(name, args)
    specs, mapping = _catalog()
    known = _known_names(specs, mapping)
    spec = find_spec(name, specs, mapping) if name else None
    if spec is None or name not in known:
        return {
            "ok": False,
            "error": f"unknown tool {name}",
            "known": sorted(known),
        }
    schema = full_schema(spec, name)
    if not tool_allowed(name, destination=destination, known=known):
        return {
            "ok": False,
            "error": f"tool {name} is not available",
            "schema": schema,
        }
    errors = validate_args(spec_parameters(spec), args)
    if errors:
        return {
            "ok": False,
            "error": "; ".join(errors),
            "schema": schema,
        }
    tool = mapping.get(name)
    if tool is None:
        return {
            "ok": False,
            "error": f"unknown tool {name}",
            "known": sorted(known),
        }
    try:
        result = tool(deps, **args)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:
        log.exception("run_tool dispatch %s failed", name)
        return {"ok": False, "error": type(exc).__name__, "schema": schema}
    if isinstance(result, dict):
        return result
    return {"ok": True, "result": result}

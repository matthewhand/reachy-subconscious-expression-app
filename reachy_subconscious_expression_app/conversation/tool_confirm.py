"""Speak a short confirmation after simple tools — no second LLM round.

Settings and mode mutations already return ``{"ok", "say"}``. Narrating
those with another chat completion doubles LAN first-token time. Tools
whose output must be summarised (camera, report_settings, lookup_tool,
delegates, …) still take the follow-up stream.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

# Catalog names only. Mode routing stays on the tool call, never on
# transcript keywords.
SIMPLE_CONFIRM_TOOLS = frozenset({
    "set_volume_preference",
    "audio_control",
    "set_idle_sleep_time",
    "set_idle_rest_time",
    "go_to_sleep",
    "silence",
    "set_mode",
    "set_processing_scope",
    "set_think_cue",
    "unlock_sleep",
    "set_wake_listening",
    "set_wake_words",
    "set_noise_wake",
    "set_noise_wake_return_time",
    "set_no_person_aggressive_time",
    "sleep_quiet",
    "quiet_hours",
})

RUN_TOOL_NAME = "run_tool"
DEFAULT_LINE = "Okay."
SLEEP_LINE = "Okay, going to sleep."


def parse_result(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str) or not content.strip():
        return {}
    try:
        data = json.loads(content)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _recover(name: str, args: Any) -> tuple[str, dict[str, Any]]:
    """Split leaked tag markup the same way dispatch does (#173)."""
    parsed = parse_args(args)
    try:
        from ..conscious.conv_tool_index import recover_run_tool_call
    except ImportError:
        return name, parsed
    clean, recovered = recover_run_tool_call(name, parsed)
    if not isinstance(recovered, dict):
        return name, parsed
    return clean, recovered


def recovered_name_args(call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Catalog name and args after ``run_tool`` unwrap + markup recovery."""
    name, args = _recover(str(call.get("name") or "").strip(), call.get("arguments"))
    if name != RUN_TOOL_NAME:
        return name, args
    inner = str(args.get("name") or "").strip()
    inner_args = args.get("args") if "args" in args else {}
    if not inner:
        return name, parse_args(inner_args)
    return _recover(inner, inner_args)


def effective_name(call: dict[str, Any]) -> str:
    """Native name, or the recovered catalog name inside ``run_tool``."""
    name, _ = recovered_name_args(call)
    return name


def needs_followup(calls: Iterable[dict[str, Any]]) -> bool:
    """True when any call must be summarised by a second model round."""
    items = list(calls or [])
    if not items:
        return False
    return any(effective_name(c) not in SIMPLE_CONFIRM_TOOLS for c in items)


def _template(name: str, result: dict[str, Any]) -> str:
    say = str(result.get("say") or "").strip()
    if say:
        return say
    if name == "go_to_sleep":
        return SLEEP_LINE
    if name == "set_mode":
        # statue_rest / unknown must not claim we are going to sleep.
        mode = str(result.get("mode") or "").strip().lower()
        if mode in ("sleep", "sleep_lock"):
            return SLEEP_LINE
        return DEFAULT_LINE
    if name == "silence":
        return DEFAULT_LINE
    vol = result.get("volume_pct")
    if name in ("set_volume_preference", "audio_control") and vol is not None:
        try:
            return f"Okay, volume is {int(vol)} percent."
        except (TypeError, ValueError):
            return DEFAULT_LINE
    idle = result.get("idle_sleep_s")
    if name == "set_idle_sleep_time" and idle is not None:
        try:
            n = float(idle)
            if n >= 120 and abs(n / 60 - round(n / 60)) < 0.05:
                return f"Okay, I'll go to sleep after {int(round(n / 60))} minutes idle."
            if n == 60:
                return "Okay, I'll go to sleep after 1 minute idle."
            return f"Okay, I'll go to sleep after {int(round(n))} seconds idle."
        except (TypeError, ValueError):
            return DEFAULT_LINE
    return DEFAULT_LINE


def confirmation_for(
    calls: Iterable[dict[str, Any]],
    results: Iterable[Any],
) -> str | None:
    """Spoken line when every call is a simple confirm; else ``None``."""
    items = list(calls or [])
    if not items or needs_followup(items):
        return None
    texts: list[str] = []
    result_list = list(results or [])
    for i, call in enumerate(items):
        raw = result_list[i] if i < len(result_list) else ""
        texts.append(_template(effective_name(call), parse_result(raw)))
    line = " ".join(t for t in texts if t).strip()
    return line or DEFAULT_LINE

#!/usr/bin/env python3
"""Offline eval of hybrid tool-index routing (not run by CI).

Sends canned utterances to an OpenAI-compatible chat endpoint taken only
from env (REACHY_LAN_BASE_URL / REACHY_LAN_LLM_URL / LOCAL_LLM_URL and
friends) and checks the chosen tool. Never hardcodes hosts, keys, or
device home paths.

Exit 0 when every case matches, 2 when the endpoint/model env is unset
(skip), 1 on a routing miss or HTTP error.

  REACHY_LAN_BASE_URL / REACHY_LAN_PROXY_URL / REACHY_LAN_LLM_URL / LOCAL_LLM_URL
  REACHY_LAN_LLM_MODEL / LOCAL_LLM_MODEL / REACHY_EVAL_MODEL
  REACHY_LAN_PROXY_KEY_ENV  (name of the env that holds the key)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]

CASES: list[dict[str, Any]] = [
    {
        "utterance": "Set your idle sleep time to 5 minutes",
        "expect_tool": "run_tool",
        "expect_name": "set_idle_sleep_time",
    },
    {
        "utterance": "Set your speaker volume to 40 percent",
        "expect_tool": "set_volume_preference",
    },
    {
        "utterance": "turn the volume down a bit",
        "expect_any": [
            {"expect_tool": "set_volume_preference"},
            {"expect_tool": "run_tool", "expect_name": "audio_control"},
        ],
    },
    {
        "utterance": "Be quiet for a moment",
        "expect_tool": "silence",
    },
    {
        "utterance": "Sleep now",
        "expect_tool": "go_to_sleep",
    },
    {
        "utterance": "What is the current mode?",
        "expect_tool": "run_tool",
        "expect_name": "get_mode",
    },
]

_URL_ENVS = (
    "REACHY_LAN_LLM_URL",
    "REACHY_LAN_BASE_URL",
    "REACHY_LAN_PROXY_URL",
    "LOCAL_LLM_URL",
)
_MODEL_ENVS = (
    "REACHY_LAN_LLM_MODEL",
    "LOCAL_LLM_MODEL",
    "REACHY_EVAL_MODEL",
)


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def resolve_eval_url() -> str | None:
    """OpenAI-compatible chat URL from env only. Empty when unset."""
    raw = ""
    for name in _URL_ENVS:
        raw = _env(name)
        if raw:
            break
    if not raw:
        return None
    try:
        from reachy_subconscious_expression_app.core.processing_scope import (
            chat_completions_url,
        )
        return chat_completions_url(raw) or None
    except Exception:
        u = raw.rstrip("/")
        for suffix in ("/chat/completions",):
            if u.endswith(suffix):
                return u
        if u.endswith("/v1"):
            return u + "/chat/completions"
        return u + "/v1/chat/completions"


def resolve_eval_model() -> str:
    for name in _MODEL_ENVS:
        value = _env(name)
        if value:
            return value
    return ""


def resolve_eval_key() -> str:
    try:
        from reachy_subconscious_expression_app.core.processing_scope import (
            proxy_key,
        )
        return proxy_key() or _env("LOCAL_LLM_KEY")
    except Exception:
        named = _env("REACHY_LAN_PROXY_KEY_ENV") or "LOCAL_LLM_KEY"
        return _env(named)


def chosen_call(response: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return (tool_name, args) from a chat-completions body."""
    choices = response.get("choices") or []
    if not choices:
        return "", {}
    msg = (choices[0] or {}).get("message") or {}
    calls = msg.get("tool_calls") or []
    if not calls:
        fn = msg.get("function_call") or {}
        name = str(fn.get("name") or "")
        return name, _parse_args(fn.get("arguments"))
    first = calls[0] or {}
    raw_fn = first.get("function")
    fn = raw_fn if isinstance(raw_fn, dict) else first
    name = str((fn.get("name") if isinstance(fn, dict) else None) or "")
    args_raw = fn.get("arguments") if isinstance(fn, dict) else None
    return name, _parse_args(args_raw)


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def expected_label(case: dict[str, Any]) -> str:
    """Human-readable expected-tool text for a fail line. Safe for expect_any."""
    options = case.get("expect_any") or [case]
    parts: list[str] = []
    for opt in options:
        if not isinstance(opt, dict):
            continue
        tool = opt.get("expect_tool") or "-"
        name = opt.get("expect_name")
        parts.append(f"{tool} name={name}" if name else str(tool))
    return " or ".join(parts) if parts else "-"


def case_matches(case: dict[str, Any], tool: str, args: dict[str, Any]) -> bool:
    options = case.get("expect_any") or [case]
    return any(_one_match(opt, tool, args) for opt in options)


def _one_match(case: dict[str, Any], tool: str, args: dict[str, Any]) -> bool:
    if tool != case.get("expect_tool"):
        return False
    expect_name = case.get("expect_name")
    if not expect_name:
        return True
    inner = str(args.get("name") or "")
    return inner == expect_name


def _canned_specs() -> list[dict[str, Any]]:
    names = [
        "go_to_sleep", "silence", "set_volume_preference",
        "set_idle_sleep_time", "set_idle_rest_time", "set_mode",
        "get_mode", "camera", "audio_control", "enter_guard",
        "unlock_sleep", "report_settings", "describe_current_expression",
        "delegate_to_agent", "desk_ping", "home_assistant_get_states",
    ]
    out = []
    for name in names:
        props: dict[str, Any] = {"reason": {"type": "string"}}
        if name == "set_volume_preference":
            props = {"percent": {"type": "integer"}}
        elif name == "audio_control":
            props = {
                "volume": {"type": "integer"},
                "volume_delta": {"type": "integer"},
                "sfx_enabled": {"type": "boolean"},
            }
        elif name == "set_idle_sleep_time":
            props = {"minutes": {"type": "number"}, "seconds": {"type": "number"}}
        elif name == "set_mode":
            props = {"mode": {"type": "string"}}
        out.append({
            "type": "function",
            "name": name,
            "description": f"{name.replace('_', ' ')} catalog tool.",
            "parameters": {"type": "object", "properties": props},
        })
    return out


def _live_specs() -> list[Any]:
    try:
        from reachy_mini_conversation_app.tools import core_tools as core
        specs = list(getattr(core, "ALL_TOOL_SPECS", None) or [])
        if specs:
            return specs
    except Exception:
        pass
    return _canned_specs()


def build_payload(utterance: str, model: str) -> dict[str, Any]:
    from reachy_subconscious_expression_app.conscious import conv_tool_index as cti

    tools, instructions, _meta = cti.apply_tool_index(
        _live_specs(),
        "You are Reachy, a friendly robot. Call a tool when asked.",
        destination="lan",
    )
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": utterance},
        ],
        "tools": tools,
        "tool_choice": "auto",
        "max_tokens": 256,
        "temperature": 0,
    }


def _post(url: str, payload: dict[str, Any], key: str) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"request failed: {exc.reason}") from exc


def _with_repo_on_path() -> None:
    """Put the repo on sys.path only for a live CLI run, never at import."""
    root = str(ROOT)
    if root not in sys.path:
        sys.path.append(root)


def main(argv: list[str] | None = None) -> int:
    _with_repo_on_path()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the hybrid payload for the first case and exit.",
    )
    args = parser.parse_args(argv)
    url = resolve_eval_url()
    model = resolve_eval_model()
    if args.dry_run:
        payload = build_payload(CASES[0]["utterance"], model or "eval-model")
        tools = [t.get("function", {}).get("name") for t in payload.get("tools") or []]
        print(json.dumps({
            "url_set": bool(url),
            "model_set": bool(model),
            "native_tools": tools,
            "system_has_idle": "set_idle_sleep_time" in payload["messages"][0]["content"],
            "cases": [c["utterance"] for c in CASES],
        }, indent=2))
        return 0
    if not url or not model:
        print(
            "skip: set REACHY_LAN_BASE_URL (or REACHY_LAN_LLM_URL / "
            "LOCAL_LLM_URL) and REACHY_LAN_LLM_MODEL (or LOCAL_LLM_MODEL)",
            file=sys.stderr,
        )
        return 2
    key = resolve_eval_key()
    failed = 0
    for case in CASES:
        payload = build_payload(case["utterance"], model)
        try:
            body = _post(url, payload, key)
        except Exception as exc:
            print(f"FAIL {case['utterance']!r}: {exc}")
            failed += 1
            continue
        tool, call_args = chosen_call(body)
        ok = case_matches(case, tool, call_args)
        tag = "OK" if ok else "FAIL"
        print(f"{tag} {case['utterance']!r} -> {tool} {json.dumps(call_args)}")
        if not ok:
            failed += 1
            print(f"  expected {expected_label(case)}")
    if failed:
        print(f"{failed}/{len(CASES)} missed")
        return 1
    print(f"{len(CASES)}/{len(CASES)} matched")
    return 0


if __name__ == "__main__":
    sys.exit(main())

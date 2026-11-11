"""M30.5 — LLM + MCP test harness (no motors, no TTS).

CLI entry-point lives at `bin/llm_test_harness.py` which is a thin shim
calling `main()` here. All logic lives in this module so it's importable
and unit-testable.

What it does:
  - Loads the curated `external_profiles/subconscious_expression/tools.txt`
    set as conv-app `Tool` subclasses.
  - Optionally launches a stdio MCP bridge (`--mcp-bridge`) and merges its
    remote tools as synthetic `_MCPProxyTool`s.
  - Builds the system prompt the live profile would use
    (instructions + optional persona attitude + enabled-bridges addendum).
  - Either calls the LLM (`--prompt`), prints a dry-run summary
    (`--dry-run`), enumerates remote tools (`--list-mcp-tools`), or
    manually dispatches one tool (`--invoke`).

Motor safety: desire-tools have `REACHY_DESIRES_PATH` redirected to a
tempfile so no motion ever fires from this process.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Iterable, Mapping
from unittest.mock import MagicMock


log = logging.getLogger("harness")

# This module lives at <repo>/reachy_subconscious_expression_app/llm/llm_harness.py
# (moved into the llm/ package in the 2026-06-16 restructure), so the repo root —
# where external_profiles/ + external_tools/ live — is THREE parents up
# (llm_harness.py -> llm -> reachy_subconscious_expression_app -> <repo>).
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
EXT_TOOLS = REPO_ROOT / "external_tools"
DEFAULT_PROFILE_DIR = REPO_ROOT / "external_profiles" / "subconscious_expression"
DEFAULT_HA_SPEC = Path.home() / "refs" / "openapi-specs" / "home-assistant.yaml"
from ..core.credentials import DEFAULT_ENV_FILE  # honours REACHY_ENV_FILE + fallback chain
from ..core.redaction import redact_tokens, safe_repr


# ---- tool-spec helpers ---------------------------------------------------

def to_openai_tool_spec(t) -> dict:
    """Convert any tool-like object (Tool subclass *or* _MCPProxyTool) into an
    OpenAI chat-completions tool spec."""
    return {
        "type": "function",
        "function": {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters_schema,
        },
    }


def check_no_name_collisions(tools: Iterable) -> None:
    """Raise ValueError if any two tools share a `name`.

    OpenAI chat-completions and the Realtime API both reject a tools array
    with duplicate function names, returning a 400 that aborts the whole
    request. Catching this early gives a clear, debuggable error instead.
    """
    seen: dict[str, int] = {}
    for t in tools:
        seen[t.name] = seen.get(t.name, 0) + 1
    dupes = sorted([n for n, c in seen.items() if c > 1])
    if dupes:
        raise ValueError(
            f"duplicate tool name(s) across profile + MCP bridges: {dupes}. "
            "Pick a unique name or filter the colliding tools out of the bridge."
        )


# ---- MCP bridge ----------------------------------------------------------

class _MCPProxyTool:
    """Synthetic Tool-like wrapper around one remote tool exposed by an MCP server.

    Quacks like a conv-app Tool (name/description/parameters_schema + async
    __call__) so the harness dispatch path doesn't have to special-case it.
    """

    def __init__(self, name: str, description: str, parameters_schema: dict, session):
        self.name = name
        self.description = description or ""
        self.parameters_schema = parameters_schema or {"type": "object", "properties": {}}
        self._session = session

    async def __call__(self, deps, **kwargs) -> dict:
        result = await self._session.call_tool(self.name, kwargs)
        texts = []
        for block in (result.content or []):
            text = getattr(block, "text", None)
            if text is not None:
                texts.append(text)
        return {
            "ok": not getattr(result, "isError", False),
            "tool": self.name,
            "content": "\n".join(texts) if texts else None,
        }


def resolve_bridge_launch(
    bridge_name: str,
    *,
    registry=None,
    env_file: Path | None = None,
    base_env: Mapping[str, str] | None = None,
):
    """Look `bridge_name` up in the MCP registry and return a fully-resolved LaunchConfig.

    Replaces the old hardcoded `_bridge_env_for("home_assistant")` — every
    bridge is now a registry entry whose env values use `${VAR}` notation
    and get expanded against {.env, os.environ}.
    """
    from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
    from reachy_subconscious_expression_app.integrations.mcp_launch import resolve_server

    registry = registry or MCPRegistry()
    server = registry.get(bridge_name)
    if server is None:
        known = [s.id for s in registry.list_all()]
        raise SystemExit(
            f"unknown --mcp-bridge {bridge_name!r}; not in registry. Known: {known}"
        )
    return resolve_server(
        server,
        env_file=env_file or DEFAULT_ENV_FILE,
        base_env=base_env,
    )


def _apply_tool_filter(remote_tools, server) -> list:
    """If `server` has a tool_filter, drop tools that don't pass.

    server.tool_filter shape (M29.3): {"mode": "whitelist"|"blacklist"|"none", "tools": [...]}.
    `none` (or no filter) means all tools pass through.
    """
    flt = getattr(server, "tool_filter", None) or {}
    mode = flt.get("mode") or "none"
    names = set(flt.get("tools") or [])
    if mode == "whitelist":
        return [t for t in remote_tools if t.name in names]
    if mode == "blacklist":
        return [t for t in remote_tools if t.name not in names]
    return list(remote_tools)


async def _open_mcp_bridge(stack: AsyncExitStack, bridge_name: str) -> list[_MCPProxyTool]:
    """Launch a stdio MCP bridge inside `stack`; return its tools as _MCPProxyTool list."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry

    cfg = resolve_bridge_launch(bridge_name)
    registry = MCPRegistry()
    server = registry.get(bridge_name)

    env = {**os.environ, **cfg.env}
    import shutil
    if shutil.which(cfg.command, path=env.get("PATH")) is None:
        raise FileNotFoundError(
            f"MCP bridge {bridge_name!r}: command {cfg.command!r} not found on PATH")
    log.info("launching MCP bridge %r: %s %s", bridge_name, cfg.command, " ".join(cfg.args))
    params = StdioServerParameters(command=cfg.command, args=cfg.args, env=env)
    read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    listing = await session.list_tools()

    filtered = _apply_tool_filter(listing.tools, server)
    if len(filtered) != len(listing.tools):
        log.info("tool filter applied: %d → %d", len(listing.tools), len(filtered))

    tools = [
        _MCPProxyTool(
            name=t.name,
            description=t.description or "",
            parameters_schema=t.inputSchema or {"type": "object", "properties": {}},
            session=session,
        )
        for t in filtered
    ]
    log.info("MCP bridge %r exposed %d tools (after filter)", bridge_name, len(tools))
    return tools


# ---- profile-tool loader -------------------------------------------------

def load_tool_instances(profile_tools_txt: Path) -> list:
    """Instantiate every Tool subclass whose name is listed in `tools.txt`."""
    if str(EXT_TOOLS) not in sys.path:
        sys.path.insert(0, str(EXT_TOOLS))
    os.environ.setdefault("REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY", str(EXT_TOOLS))
    os.environ.setdefault("AUTOLOAD_EXTERNAL_TOOLS", "1")
    names = [
        line.strip() for line in profile_tools_txt.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    instances = []
    for name in names:
        try:
            mod = __import__(name)
        except Exception as e:
            log.warning("could not import tool %r: %s", name, e)
            continue
        for attr in dir(mod):
            obj = getattr(mod, attr)
            try:
                from reachy_mini_conversation_app.tools.core_tools import Tool
                if isinstance(obj, type) and issubclass(obj, Tool) and obj is not Tool:
                    instances.append(obj())
                    break
            except Exception:
                continue
    return instances


def _fake_deps():
    deps = MagicMock()
    deps.reachy_mini = MagicMock()
    deps.movement_manager = MagicMock()
    return deps


async def dispatch_tool_call(tool, name: str, args: dict) -> dict:
    """Run a tool's __call__ with safety redirections in place."""
    return await tool(_fake_deps(), **args)


# ---- top-level orchestration --------------------------------------------

async def run_one(
    prompt: str | None,
    *,
    persona: str | None = None,
    dry_run: bool = False,
    mcp_bridge: str | None = None,
    list_mcp_tools: bool = False,
    invoke: str | None = None,
    invoke_args: dict | None = None,
    profile_dir: Path | None = None,
) -> int:
    profile_dir = profile_dir or DEFAULT_PROFILE_DIR
    tools_txt = profile_dir / "tools.txt"
    instructions_txt = profile_dir / "instructions.txt"

    if list_mcp_tools and not mcp_bridge:
        log.error("--list-mcp-tools requires --mcp-bridge")
        return 2

    if not tools_txt.exists() or not instructions_txt.exists():
        log.error("missing profile files at %s", profile_dir)
        return 2

    tools = load_tool_instances(tools_txt)
    if not tools:
        log.error("no tools loaded; aborting")
        return 2
    log.info("loaded %d profile tools: %s", len(tools), [t.name for t in tools])

    async with AsyncExitStack() as stack:
        if mcp_bridge:
            mcp_tools = await _open_mcp_bridge(stack, mcp_bridge)
            tools = tools + mcp_tools
            check_no_name_collisions(tools)
            if list_mcp_tools:
                print()
                print(f"{'=' * 60}\nMCP bridge {mcp_bridge!r} exposes {len(mcp_tools)} tools\n{'=' * 60}")
                for t in mcp_tools:
                    print(f"  - {t.name}")
                    if t.description:
                        first_line = t.description.strip().splitlines()[0][:100]
                        print(f"      {first_line}")
                return 0

        if invoke:
            target = next((t for t in tools if t.name == invoke), None)
            if target is None:
                log.error("--invoke %r: no such tool. Available: %s",
                          invoke, [t.name for t in tools])
                return 4
            print()
            print(f"{'=' * 60}\nMANUAL INVOKE: {invoke}({safe_repr(invoke_args or {}, max_length=200)})\n{'=' * 60}")
            result = await dispatch_tool_call(target, invoke, invoke_args or {})
            preview = safe_repr(result, max_length=800)
            print(f"  → result: {preview}")
            return 0

        return await _llm_flow(
            tools=tools,
            prompt=prompt,
            persona=persona,
            instructions_txt=instructions_txt,
            dry_run=dry_run,
        )


async def _llm_flow(*, tools, prompt, persona, instructions_txt, dry_run) -> int:
    if not prompt:
        log.error("--prompt is required unless using --list-mcp-tools or --invoke")
        return 2

    sys_prompt = instructions_txt.read_text()
    if persona:
        from reachy_subconscious_expression_app.identity.personas import persona_by_name
        p = persona_by_name(persona)
        if p is None:
            log.warning("unknown persona %r; using profile default", persona)
        else:
            sys_prompt = f"{p.attitude}\n\n{sys_prompt}"
            log.info("persona=%s voice=%s wake_emotion=%s", p.name, p.voice, p.wake_emotion)

    from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry
    mcp_addendum = MCPRegistry().aggregated_prompt_addendum()
    if mcp_addendum:
        sys_prompt = f"{sys_prompt}\n\n{mcp_addendum}"
        log.info("appended MCP prompt addendum (%d bytes)", len(mcp_addendum))

    # M17 — cold-start primitive preload (default on; toggle via env)
    from reachy_subconscious_expression_app.behaviours.cold_start import cold_start_preamble
    preamble = cold_start_preamble()
    if preamble:
        sys_prompt = f"{sys_prompt}\n\n{preamble}"
        log.info("appended cold-start preamble (%d bytes)", len(preamble))

    openai_tool_specs = [to_openai_tool_spec(t) for t in tools]

    if dry_run:
        log.info("--dry-run: skipping LLM call. Would send:")
        print(json.dumps({
            "system_prompt_first_300": redact_tokens(sys_prompt)[:300] + "…",
            "user_message": redact_tokens(prompt),
            "tool_count": len(openai_tool_specs),
            "tool_names": [t["function"]["name"] for t in openai_tool_specs],
        }, indent=2))
        return 0

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        log.error("OPENAI_API_KEY not set; either set it or use --dry-run")
        return 3
    model = os.environ.get("MODEL_NAME") or "gpt-4o-mini"
    # OPENAI_API_KEY is LiteLLM-only on this robot. Never default the
    # SDK to api.openai.com (that 401s and leaks the proxy token).
    base_url = (
        (os.environ.get("OPENAI_BASE_URL") or "").strip()
        or (os.environ.get("OPENAI_API_BASE") or "").strip()
    )
    if not base_url:
        log.error(
            "OPENAI_BASE_URL not set; OPENAI_API_KEY is LiteLLM-only — "
            "refusing to call api.openai.com. Set OPENAI_BASE_URL or use --dry-run"
        )
        return 3
    try:
        from openai import AsyncOpenAI
    except ImportError:
        log.error("openai SDK not installed")
        return 3

    kwargs = {"api_key": api_key, "base_url": base_url}
    client = AsyncOpenAI(**kwargs)

    log.info("calling %s @ %s", model, base_url)
    resp = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": prompt},
        ],
        tools=openai_tool_specs,
        tool_choice="auto",
    )
    msg = resp.choices[0].message
    print()
    print("=" * 60)
    reply = redact_tokens(msg.content) if msg.content else "(no text — only tool calls)"
    print(f"LLM reply: {reply}")
    print("=" * 60)

    for tc in (msg.tool_calls or []):
        fn = tc.function
        try:
            args = json.loads(fn.arguments or "{}")
        except Exception:
            args = {}
        print(f"\nTOOL CALL: {fn.name}({safe_repr(args)})")
        target = next((t for t in tools if t.name == fn.name), None)
        if target is None:
            print(f"  → no handler for {fn.name}")
            continue
        with tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False) as tmp:
            test_queue = tmp.name
        prev_q = os.environ.get("REACHY_DESIRES_PATH")
        os.environ["REACHY_DESIRES_PATH"] = test_queue
        try:
            result = await dispatch_tool_call(target, fn.name, args)
        finally:
            if prev_q is None:
                os.environ.pop("REACHY_DESIRES_PATH", None)
            else:
                os.environ["REACHY_DESIRES_PATH"] = prev_q
        print(f"  → result: {safe_repr(result, max_length=300)}")
        try:
            with open(test_queue) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        d = json.loads(line)
                        print(f"  → would enqueue: intent={d['intent']} primitives={d.get('primitives')} announce={d.get('announce_text') or '—'}")
        except Exception:
            pass

    return 0


# ---- CLI ----------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s harness | %(message)s",
    )
    p = argparse.ArgumentParser()
    p.add_argument("--prompt", default=None, help="User message to send the LLM.")
    p.add_argument("--persona", default=None, help="Override profile attitude with this persona's (Nabu, Luna, etc.).")
    p.add_argument("--dry-run", action="store_true", help="Don't call the LLM; just show what would be sent.")
    p.add_argument("--mcp-bridge", default=None, help="Launch a stdio MCP bridge and merge its tools (e.g. 'home_assistant').")
    p.add_argument("--list-mcp-tools", action="store_true", help="With --mcp-bridge: list discovered remote tools and exit.")
    p.add_argument("--invoke", default=None, help="Manually invoke one tool by name (bypasses the LLM).")
    p.add_argument("--invoke-args", default="{}", help="JSON object of arguments for --invoke (default: {}).")
    args = p.parse_args(argv)
    try:
        invoke_args = json.loads(args.invoke_args)
    except json.JSONDecodeError as e:
        log.error("--invoke-args must be valid JSON: %s", e)
        return 2
    return asyncio.run(run_one(
        args.prompt,
        persona=args.persona,
        dry_run=args.dry_run,
        mcp_bridge=args.mcp_bridge,
        list_mcp_tools=args.list_mcp_tools,
        invoke=args.invoke,
        invoke_args=invoke_args,
    ))

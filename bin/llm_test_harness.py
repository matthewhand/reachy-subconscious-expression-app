#!/usr/bin/env python3
"""M30.5 — LLM + MCP test harness (no motors, no TTS).

Lets you give a synthetic user prompt to an LLM that has the same tool
surface our conversation profile exposes, and observe:
  - the LLM's text reply
  - what tool calls it emits
  - what each tool's handler returns (HA tools curl HA for real; desire-tools
    are redirected to a *test queue* so the subconscious doesn't drain them
    into the motor pipeline)

Usage:
    python bin/llm_test_harness.py --prompt "Turn the kitchen light on"
    python bin/llm_test_harness.py --prompt "How many lights are on?" --dry-run
    python bin/llm_test_harness.py --prompt "Dance for me" --persona Luna

    # End-to-end MCP routing demo (LLM -> client-dispatch -> stdio proxy -> HA):
    python bin/llm_test_harness.py --mcp-bridge home_assistant --list-mcp-tools
    python bin/llm_test_harness.py --mcp-bridge home_assistant \\
        --invoke get_states --invoke-args '{}'
    python bin/llm_test_harness.py --mcp-bridge home_assistant \\
        --prompt "How many lights are on?"   # needs OPENAI_API_KEY

LLM endpoint:
  - Reads OPENAI_API_KEY + (optional) OPENAI_BASE_URL + (optional) MODEL_NAME from env
  - `--dry-run` skips the LLM call and just prints what tools WOULD be sent
  - `--invoke <name>` skips the LLM and manually dispatches one tool call
    (proves the client-dispatch path end-to-end without needing LLM credentials)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s harness | %(message)s",
)
log = logging.getLogger("harness")


# Add external_tools to path so the conv app's loader pattern works
EXT_TOOLS = Path(__file__).resolve().parent.parent / "external_tools"
sys.path.insert(0, str(EXT_TOOLS))


def _to_openai_tool_spec(t) -> dict:
    """Convert a conv-app Tool subclass into an OpenAI chat-completions tool spec."""
    return {
        "type": "function",
        "function": {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters_schema,
        },
    }


# ---- MCP bridge -----------------------------------------------------------

class _MCPProxyTool:
    """Synthetic Tool-like wrapper around one remote tool exposed by an MCP server.

    Quacks like a conv-app Tool (name/description/parameters_schema + async
    __call__) so the harness dispatch path doesn't have to special-case it.
    """

    def __init__(self, name: str, description: str, parameters_schema: dict, session):
        self.name = name
        self.description = description
        self.parameters_schema = parameters_schema or {"type": "object", "properties": {}}
        self._session = session

    async def __call__(self, deps, **kwargs):
        result = await self._session.call_tool(self.name, kwargs)
        # mcp.types.CallToolResult → list[ContentBlock]; flatten to text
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


def _bridge_env_for(bridge_name: str) -> tuple[list[str], dict[str, str]]:
    """Return (uvx-args, env-overlay) for a known bridge.

    Only `home_assistant` is wired today; M29's subprocess manager will
    generalize this from `mcp_servers_seed.json`.
    """
    if bridge_name != "home_assistant":
        raise SystemExit(f"unknown --mcp-bridge {bridge_name!r}; only 'home_assistant' wired today")
    ha_url = os.environ.get("HA_URL")
    ha_token = os.environ.get("HA_TOKEN")
    if not ha_url or not ha_token:
        # Fall back to docs-repo .env if available
        env_file = Path.home() / "reachy-boot" / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                if line.startswith("HA_URL=") and not ha_url:
                    ha_url = line.split("=", 1)[1].strip().strip('"\'')
                elif line.startswith("HA_TOKEN=") and not ha_token:
                    ha_token = line.split("=", 1)[1].strip().strip('"\'')
    if not ha_url or not ha_token:
        raise SystemExit("HA_URL + HA_TOKEN must be set in env or ~/reachy-boot/.env")
    spec = Path.home() / "refs" / "openapi-specs" / "home-assistant.yaml"
    if not spec.exists():
        raise SystemExit(f"missing OpenAPI spec at {spec}")
    return (
        ["mcp-openapi-proxy"],
        {
            "OPENAPI_SPEC_URL": f"file://{spec}",
            "OPENAPI_SPEC_FORMAT": "yaml",
            "SERVER_URL_OVERRIDE": f"{ha_url.rstrip('/')}/api",
            "API_KEY": ha_token,
            "API_AUTH_TYPE": "Bearer",
        },
    )


def load_tool_instances(profile_tools_txt: Path) -> list:
    """Instantiate every Tool subclass whose name is listed in tools.txt."""
    # Trigger the conv app's loader for the curated set
    os.environ.setdefault("REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY", str(EXT_TOOLS))
    os.environ.setdefault("AUTOLOAD_EXTERNAL_TOOLS", "1")
    # Bypass the conv-app profile machinery: just import each file by stem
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
        # Each tool file defines one Tool subclass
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


async def _open_mcp_bridge(stack, bridge_name: str) -> list[_MCPProxyTool]:
    """Launch the named stdio MCP bridge inside `stack` and return its tools as _MCPProxyTool."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    args, env_overlay = _bridge_env_for(bridge_name)
    env = {**os.environ, **env_overlay}
    log.info("launching MCP bridge %r: uvx %s", bridge_name, " ".join(args))
    params = StdioServerParameters(command="uvx", args=args, env=env)
    read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    listing = await session.list_tools()
    tools = []
    for t in listing.tools:
        tools.append(_MCPProxyTool(
            name=t.name,
            description=t.description or "",
            parameters_schema=t.inputSchema or {"type": "object", "properties": {}},
            session=session,
        ))
    log.info("MCP bridge %r exposed %d tools", bridge_name, len(tools))
    return tools


async def run_one(
    prompt: str | None,
    *,
    persona: str | None = None,
    dry_run: bool = False,
    mcp_bridge: str | None = None,
    list_mcp_tools: bool = False,
    invoke: str | None = None,
    invoke_args: dict | None = None,
) -> int:
    from contextlib import AsyncExitStack
    profile_dir = Path(__file__).resolve().parent.parent / "external_profiles" / "subconscious_expression"
    tools_txt = profile_dir / "tools.txt"
    instructions_txt = profile_dir / "instructions.txt"

    if not tools_txt.exists() or not instructions_txt.exists():
        log.error("missing profile files at %s", profile_dir)
        return 2

    # Build tool surface
    tools = load_tool_instances(tools_txt)
    if not tools:
        log.error("no tools loaded; aborting")
        return 2
    log.info("loaded %d profile tools: %s", len(tools), [t.name for t in tools])

    async with AsyncExitStack() as stack:
        if mcp_bridge:
            mcp_tools = await _open_mcp_bridge(stack, mcp_bridge)
            tools = tools + mcp_tools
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
            print(f"{'=' * 60}\nMANUAL INVOKE: {invoke}({json.dumps(invoke_args or {})})\n{'=' * 60}")
            result = await dispatch_tool_call(target, invoke, invoke_args or {})
            preview = json.dumps(result)
            if len(preview) > 800:
                preview = preview[:800] + "…"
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

    # Build system prompt (with optional persona attitude override)
    sys_prompt = instructions_txt.read_text()
    if persona:
        from reachy_subconscious_expression_app.personas import persona_by_name
        p = persona_by_name(persona)
        if p is None:
            log.warning("unknown persona %r; using profile default", persona)
        else:
            sys_prompt = f"{p.attitude}\n\n{sys_prompt}"
            log.info("persona=%s voice=%s wake_emotion=%s", p.name, p.voice, p.wake_emotion)

    # Aggregate MCP prompt fragments from any enabled bridges
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    mcp_addendum = MCPRegistry().aggregated_prompt_addendum()
    if mcp_addendum:
        sys_prompt = f"{sys_prompt}\n\n{mcp_addendum}"
        log.info("appended MCP prompt addendum (%d bytes)", len(mcp_addendum))

    openai_tool_specs = [_to_openai_tool_spec(t) for t in tools]

    if dry_run:
        log.info("--dry-run: skipping LLM call. Would send:")
        print(json.dumps({
            "system_prompt_first_300": sys_prompt[:300] + "…",
            "user_message": prompt,
            "tool_count": len(openai_tool_specs),
            "tool_names": [t["function"]["name"] for t in openai_tool_specs],
        }, indent=2))
        return 0

    # Real LLM call
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        log.error("OPENAI_API_KEY not set; either set it or use --dry-run")
        return 3
    model = os.environ.get("MODEL_NAME") or "gpt-4o-mini"
    base_url = os.environ.get("OPENAI_BASE_URL")
    try:
        from openai import AsyncOpenAI
    except ImportError:
        log.error("openai SDK not installed")
        return 3

    kwargs = {"api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
    client = AsyncOpenAI(**kwargs)

    log.info("calling %s @ %s", model, base_url or "api.openai.com")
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
    print(f"LLM reply: {msg.content or '(no text — only tool calls)'}")
    print("=" * 60)

    for tc in (msg.tool_calls or []):
        fn = tc.function
        try:
            args = json.loads(fn.arguments or "{}")
        except Exception:
            args = {}
        print(f"\nTOOL CALL: {fn.name}({json.dumps(args)})")
        target = next((t for t in tools if t.name == fn.name), None)
        if target is None:
            print(f"  → no handler for {fn.name}")
            continue
        # Redirect desire-tools' queue to a test path so motors don't fire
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
        print(f"  → result: {json.dumps(result)[:300]}")
        # If the tool enqueued to the test queue, surface what would have happened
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


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--prompt", default=None, help="User message to send the LLM.")
    p.add_argument("--persona", default=None, help="Override profile attitude with this persona's (Nabu, Luna, etc.).")
    p.add_argument("--dry-run", action="store_true", help="Don't call the LLM; just show what would be sent.")
    p.add_argument("--mcp-bridge", default=None, help="Launch a stdio MCP bridge and merge its tools (e.g. 'home_assistant').")
    p.add_argument("--list-mcp-tools", action="store_true", help="With --mcp-bridge: list discovered remote tools and exit.")
    p.add_argument("--invoke", default=None, help="Manually invoke one tool by name (bypasses the LLM). Proves client-dispatch end-to-end.")
    p.add_argument("--invoke-args", default="{}", help="JSON object of arguments for --invoke (default: {}).")
    args = p.parse_args()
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


if __name__ == "__main__":
    sys.exit(main())

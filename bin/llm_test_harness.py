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

LLM endpoint:
  - Reads OPENAI_API_KEY + (optional) OPENAI_BASE_URL + (optional) MODEL_NAME from env
  - `--dry-run` skips the LLM call and just prints what tools WOULD be sent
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


async def run_one(prompt: str, *, persona: str | None = None, dry_run: bool = False) -> int:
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
    log.info("loaded %d tools: %s", len(tools), [t.name for t in tools])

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
    p.add_argument("--prompt", required=True, help="User message to send the LLM.")
    p.add_argument("--persona", default=None, help="Override profile attitude with this persona's (Nabu, Luna, etc.).")
    p.add_argument("--dry-run", action="store_true", help="Don't call the LLM; just show what would be sent.")
    args = p.parse_args()
    return asyncio.run(run_one(args.prompt, persona=args.persona, dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())

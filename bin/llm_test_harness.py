#!/usr/bin/env python3
"""M30.5 — LLM + MCP test harness CLI entry point.

All logic lives in `reachy_subconscious_expression_app.llm.llm_harness` so it's
importable and unit-testable; this file is just the CLI shim.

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
"""

from __future__ import annotations

import sys

from reachy_subconscious_expression_app.llm.llm_harness import main


if __name__ == "__main__":
    sys.exit(main())

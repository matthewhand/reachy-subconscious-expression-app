"""#208: a bridge whose launcher is missing fails fast with one clear ERROR."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack

import pytest

from reachy_subconscious_expression_app.conscious.conv_mcp_tools import MCPHost
from reachy_subconscious_expression_app.llm import llm_harness


def test_missing_command_raises_before_spawn(monkeypatch):
    cfg = type("C", (), {"command": "no-such-launcher-208", "args": [], "env": {}})()
    monkeypatch.setattr(llm_harness, "resolve_bridge_launch", lambda name: cfg)

    async def go():
        async with AsyncExitStack() as st:
            await llm_harness._open_mcp_bridge(st, "home_assistant")

    with pytest.raises(FileNotFoundError, match=r"home_assistant.*no-such-launcher-208.*PATH"):
        asyncio.run(go())


def test_host_logs_one_error_without_traceback_and_does_not_wait(caplog):
    async def opener(stack, bridge_id):
        raise FileNotFoundError(f"MCP bridge {bridge_id!r}: command 'uvx' not found on PATH")

    host = MCPHost(["home_assistant"], opener=opener, setup_timeout_s=60.0)
    t0 = time.monotonic()
    with caplog.at_level(logging.WARNING):
        host.start()
    try:
        assert time.monotonic() - t0 < 5
        assert host.failed == ["home_assistant"]
        errs = [r for r in caplog.records if "not found on PATH" in r.getMessage()]
        assert errs and errs[0].levelno == logging.ERROR and errs[0].exc_info is None
        assert not any("within 60s" in r.getMessage() for r in caplog.records)
    finally:
        for name in ("stop", "close", "shutdown"):
            if hasattr(host, name):
                getattr(host, name)()
                break

"""#205: the conversation waits for the Pipecat handshake to finish, not a fixed ICE timeout."""
import asyncio
import logging
import types

import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc


def _fake(state="connecting", ready=False):
    return types.SimpleNamespace(state=state, ready=ready)


def _wait(client, timeout=None):
    return asyncio.run(pc.PipecatClient.wait_until_ready(client, timeout))


def test_start_timeout_default_and_env(monkeypatch):
    monkeypatch.delenv(pc.START_TIMEOUT_ENV, raising=False)
    assert pc.start_timeout_s() == pc.DEFAULT_START_TIMEOUT_S >= 20
    monkeypatch.setenv(pc.START_TIMEOUT_ENV, "12.5")
    assert pc.start_timeout_s() == 12.5


@pytest.mark.parametrize("bad", ["abc", "-1", "0"])
def test_start_timeout_bad_value_raises(monkeypatch, bad):
    monkeypatch.setenv(pc.START_TIMEOUT_ENV, bad)
    with pytest.raises(ValueError):
        pc.start_timeout_s()


def test_slow_handshake_is_awaited_past_the_ice_timeout(monkeypatch):
    # The 17:20 run: the offer POST took 12 s; the old wait gave up at the 5 s ICE timeout.
    monkeypatch.setenv(pc.READY_TIMEOUT_ENV, "0.1")
    monkeypatch.setenv(pc.START_TIMEOUT_ENV, "5")
    client = _fake()

    async def run():
        async def connect_later():
            await asyncio.sleep(0.4)
            client.ready = True
            client.state = "connected"
        t = asyncio.create_task(connect_later())
        ok = await pc.PipecatClient.wait_until_ready(client, None)
        await t
        return ok

    assert asyncio.run(run()) is True


def test_stuck_handshake_fails_loudly(monkeypatch, caplog):
    monkeypatch.setenv(pc.START_TIMEOUT_ENV, "0.2")
    with caplog.at_level(logging.ERROR):
        assert _wait(_fake()) is False
    assert any("not ready after" in r.getMessage() and r.levelno == logging.ERROR
               for r in caplog.records)


def test_dead_session_returns_immediately(monkeypatch):
    monkeypatch.setenv(pc.START_TIMEOUT_ENV, "30")
    import time
    t0 = time.monotonic()
    assert _wait(_fake(state="disconnected")) is False
    assert time.monotonic() - t0 < 0.5


def test_explicit_timeout_still_honoured(monkeypatch):
    monkeypatch.setenv(pc.START_TIMEOUT_ENV, "30")
    import time
    t0 = time.monotonic()
    assert _wait(_fake(), 0.1) is False
    assert time.monotonic() - t0 < 1.0

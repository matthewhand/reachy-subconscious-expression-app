"""Issue #71: the guarded OpenAI Realtime handler against a FAKE websocket
and a FAKE clock. No network: the client factory is always a fake.

``FakeBase`` mirrors the shape of the stock ``BaseRealtimeHandler`` (0.6.2):
``start_up`` retries closed sockets 3x, ``_restart_session`` reconnects,
``_run_realtime_session`` does connect -> session.update -> event loop, and
``response.done`` usage goes through ``_compute_response_cost``. The guard
must defeat every one of those spend paths.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace as NS

import pytest

from reachy_subconscious_expression_app.conversation import realtime_guard as rg
from reachy_subconscious_expression_app.conversation import guarded_realtime as gr


# ------------------------------------------------------------------ fakes
class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class ConnClosed(Exception):
    pass


class FakeConnection:
    """Async-iterable websocket. ``script`` items: an event, or a float =
    advance the fake clock by that many seconds (one poll tick each)."""

    def __init__(self, clock, script, *, ignore_close=False, endless=False):
        self.clock = clock
        self.script = list(script)
        self.ignore_close = ignore_close
        self.endless = endless
        self.closed = False
        self.close_calls = 0
        self.session_updates = []
        self.session = NS(update=self._update)

    async def _update(self, session):
        self.session_updates.append(session)

    async def close(self):
        self.close_calls += 1
        if not self.ignore_close:
            self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        while True:
            if self.closed:
                raise StopAsyncIteration
            if self.script:
                item = self.script.pop(0)
                if isinstance(item, (int, float)):
                    self.clock.t += float(item)
                    await asyncio.sleep(0)
                    continue
                if item == "DROP":
                    raise ConnClosed("abrupt")
                await asyncio.sleep(0)
                return item
            if self.endless:
                self.clock.t += 0.5
                await asyncio.sleep(0)
                continue
            # quiet line: wait for close, time passes
            self.clock.t += 0.5
            await asyncio.sleep(0)


class _ConnectCM:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        await self.conn.close()
        return False


class FakeClient:
    def __init__(self, conns):
        self.conns = list(conns)
        self.connect_kwargs = []
        self.models_called = False
        self.realtime = NS(connect=self._connect)
        self.models = NS(retrieve=self._retrieve)

    def _connect(self, **kw):
        self.connect_kwargs.append(kw)
        return _ConnectCM(self.conns.pop(0))

    async def _retrieve(self, *a, **k):
        self.models_called = True


fake_config = NS(MODEL_NAME="gpt-realtime-2", OPENAI_API_KEY=None)


class FakeBase:
    # stock BaseRealtimeHandler (0.6.2) rejects subclasses that don't
    # redefine these in their own __dict__
    _REQUIRED = ("BACKEND_PROVIDER", "SAMPLE_RATE", "REFRESH_CLIENT_ON_RECONNECT",
                 "AUDIO_INPUT_COST_PER_1M", "AUDIO_OUTPUT_COST_PER_1M",
                 "TEXT_INPUT_COST_PER_1M", "TEXT_OUTPUT_COST_PER_1M",
                 "IMAGE_INPUT_COST_PER_1M")

    def __init_subclass__(cls, **kw):
        super().__init_subclass__(**kw)
        missing = [n for n in cls._REQUIRED if n not in cls.__dict__]
        if missing:
            raise TypeError(f"{cls.__name__} must define {missing}")

    BACKEND_PROVIDER = "openai"
    SAMPLE_RATE = 24000
    REFRESH_CLIENT_ON_RECONNECT = False
    AUDIO_INPUT_COST_PER_1M = 32.0
    AUDIO_OUTPUT_COST_PER_1M = 64.0
    TEXT_INPUT_COST_PER_1M = 4.0
    TEXT_OUTPUT_COST_PER_1M = 16.0
    IMAGE_INPUT_COST_PER_1M = 5.0

    def __init__(self, deps=None, gradio_mode=False, instance_path=None, startup_voice=None):
        self.connection = None
        self.client = None
        self.cumulative_cost = 0.0
        self.persisted = False
        self.creds_prepared = False
        self.idle_signals = 0
        self.activity = []
        self.shutdown_called = False

    def _connection_closed_errors(self):
        return (ConnClosed,)

    async def _prepare_startup_credentials(self):
        self.creds_prepared = True

    def _persist_credentials_if_needed(self):
        self.persisted = True

    async def _build_realtime_client(self):  # stock: AsyncOpenAI(OPENAI_API_KEY)
        raise AssertionError("stock client builder must never run under the guard")

    def _get_session_config(self, tool_specs):
        return {"type": "realtime", "instructions": "hi",
                "audio": {"input": {"turn_detection": {"type": "server_vad"}}}}

    def _mark_activity(self, reason):
        self.activity.append(reason)

    def _compute_response_cost(self, usage):
        return 99.0  # stock full-model pricing; guard must replace it

    async def send_idle_signal(self, idle_duration):
        self.idle_signals += 1

    async def get_available_voices(self):
        await self.client.models.retrieve("x")
        return ["alloy"]

    def get_current_voice(self):
        return "cedar"

    async def start_up(self):
        await self._prepare_startup_credentials()
        self.client = await self._build_realtime_client()
        for attempt in range(1, 4):
            try:
                await self._run_realtime_session()
                return
            except self._connection_closed_errors():
                if attempt < 3:
                    continue
                raise
            finally:
                self.connection = None

    async def _restart_session(self):
        if self.connection is not None:
            await self.connection.close()
        asyncio.create_task(self._run_realtime_session())

    async def _run_realtime_session(self):
        async with self.client.realtime.connect(model=fake_config.MODEL_NAME,
                                                extra_query={"x": "y"}) as conn:
            await conn.session.update(session=self._get_session_config([]))
            self._persist_credentials_if_needed()
            self.connection = conn
            async for event in self.connection:
                if event.type == "input_audio_buffer.speech_started":
                    self._mark_activity("user_speech_started")
                if event.type == "response.done":
                    self.cumulative_cost += self._compute_response_cost(event.response.usage)

    async def shutdown(self):
        self.shutdown_called = True
        if self.connection:
            await self.connection.close()
            self.connection = None


def speech():
    return NS(type="input_audio_buffer.speech_started")


def done(audio_in=0, audio_out=0):
    return NS(type="response.done", response=NS(usage={
        "input_token_details": {"audio_tokens": audio_in},
        "output_token_details": {"audio_tokens": audio_out}}))


class TimerSpy:
    def __init__(self):
        self.timers = []

    def __call__(self, interval, fn):
        t = NS(interval=interval, fn=fn, started=False, cancelled=False, daemon=False)
        t.start = lambda: setattr(t, "started", True)
        t.cancel = lambda: setattr(t, "cancelled", True)
        self.timers.append(t)
        return t


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_RT_LEDGER_FILE", str(tmp_path / "budget.json"))
    monkeypatch.setenv("REACHY_RT_ARM_FILE", str(tmp_path / "arm.json"))
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-test-realtime")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-lan")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://litellm.invalid/v1")
    rg._reset_for_tests()
    yield
    rg._reset_for_tests()


def make(conns, *, clock=None, abort=lambda: None, authorize=True, wall=None):
    clock = clock or FakeClock()
    wall = wall or (lambda: 1_800_000_000.0)
    if authorize:
        rg.arm(source="test", clock=wall)
        d = rg.authorize(cfg=rg.GuardConfig.from_env(), locked=False, estopped=False, clock=wall)
        assert d.ok, d.reason
    client = FakeClient(conns)
    made = []

    def factory(api_key, base_url):
        made.append((api_key, base_url))
        return client

    ended = []
    timers = TimerSpy()
    cls = gr.make_guarded_handler_class(FakeBase)
    cls._guard_clock = staticmethod(clock)
    cls._guard_client_factory = staticmethod(factory)
    cls._guard_abort_check = staticmethod(abort)
    cls._guard_timer_factory = staticmethod(timers)
    cls._guard_end_callback = staticmethod(lambda reason: ended.append(reason))
    cls._guard_poll_s = 0
    h = cls(deps=None)
    return NS(h=h, client=client, made=made, ended=ended, timers=timers, clock=clock)


def run(coro, timeout=5):
    return asyncio.run(asyncio.wait_for(coro, timeout))


# ------------------------------------------------------------------ tests
def test_hard_close_at_60s(env):
    clk = FakeClock()
    # keep talking (resets idle) for 70 s of fake time
    script = []
    for _ in range(70):
        script += [speech(), 1.0]
    conn = FakeConnection(clk, script)
    x = make([conn], clock=clk)
    run(x.h.start_up())
    assert conn.closed
    assert x.h.guard_end_reason == "max_session"
    assert 60 <= x.h.guard_elapsed_s < 62
    assert x.ended == ["max_session"]


def test_idle_kill_after_15s_without_speech(env):
    clk = FakeClock()
    conn = FakeConnection(clk, [speech(), 1.0])  # then silence
    x = make([conn], clock=clk)
    run(x.h.start_up())
    assert conn.closed
    assert x.h.guard_end_reason == "idle"
    assert x.h.guard_elapsed_s < 20


def test_backstop_timer_armed_at_limit_plus_grace_and_cancelled(env):
    clk = FakeClock()
    conn = FakeConnection(clk, [])
    x = make([conn], clock=clk)
    run(x.h.start_up())
    (t,) = x.timers.timers
    assert t.started and t.daemon
    assert t.interval == pytest.approx(60 + rg.BACKSTOP_GRACE_S)
    assert t.cancelled


def test_backstop_kills_a_wedged_session(env):
    """Socket ignores close() and the watchdog is defeated: the backstop
    (normally a thread) must still end the session and signal the stop."""
    clk = FakeClock()
    conn = FakeConnection(clk, [], ignore_close=True, endless=True)
    x = make([conn], clock=clk)

    async def go():
        task = asyncio.create_task(x.h.start_up())
        for _ in range(50):
            await asyncio.sleep(0)
            if x.timers.timers:
                break
        (t,) = x.timers.timers
        x.h._guard_watchdog_disabled_for_test = True
        t.fn()  # backstop fires
        await asyncio.wait_for(task, 3)

    run(go())
    assert x.h.guard_end_reason == "backstop"
    assert x.ended == ["backstop"]
    assert conn.close_calls >= 1
    assert rg.active_ticket() is None


def test_no_reconnect_on_abrupt_drop(env):
    clk = FakeClock()
    first = FakeConnection(clk, [speech(), "DROP"])
    second = FakeConnection(clk, [speech()])
    x = make([first, second], clock=clk)
    run(x.h.start_up())
    assert len(x.client.connect_kwargs) == 1
    assert x.h.guard_end_reason == "closed"


def test_restart_session_is_refused(env):
    clk = FakeClock()
    conn = FakeConnection(clk, [speech()])
    x = make([conn, FakeConnection(clk, [])], clock=clk)

    async def go():
        task = asyncio.create_task(x.h.start_up())
        for _ in range(20):
            await asyncio.sleep(0)
        await x.h._restart_session()
        await asyncio.wait_for(task, 3)

    run(go())
    assert len(x.client.connect_kwargs) == 1


def test_second_connect_on_same_handler_refused(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk)
    run(x.h.start_up())
    with pytest.raises(RuntimeError):
        x.h.client.realtime.connect(model="gpt-realtime-mini")


def test_model_forced_to_mini_and_extra_query_dropped(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk)
    run(x.h.start_up())
    (kw,) = x.client.connect_kwargs
    assert kw["model"] == "gpt-realtime-mini"
    assert "extra_query" not in kw


def test_output_token_cap_in_session_config(env):
    clk = FakeClock()
    conn = FakeConnection(clk, [])
    x = make([conn], clock=clk)
    run(x.h.start_up())
    (sess,) = conn.session_updates
    cap = rg.GuardConfig.from_env().max_output_tokens
    assert sess["max_output_tokens"] == cap
    assert sess["instructions"] == "hi"


def test_key_isolation(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk)
    run(x.h.start_up())
    ((key, base),) = x.made
    assert key == "sk-test-realtime"
    assert base == "https://api.openai.com/v1"
    assert "litellm" not in base
    # the LAN key/base URL in the process env are untouched
    assert os.environ["OPENAI_API_KEY"] == "sk-litellm-lan"
    assert os.environ["OPENAI_BASE_URL"] == "http://litellm.invalid/v1"
    # stock credential prompt/persist never ran (it writes OPENAI_API_KEY to .env)
    assert x.h.persisted is False
    assert x.h.creds_prepared is False


def test_client_exposes_only_realtime(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk)
    run(x.h.start_up())
    with pytest.raises(AttributeError):
        x.h.client.models  # noqa: B018 — no other OpenAI API surface
    assert run(x.h.get_available_voices())
    assert x.client.models_called is False


def test_refuses_without_ticket(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk, authorize=False)
    run(x.h.start_up())
    assert x.client.connect_kwargs == []
    assert x.made == []
    assert x.h.guard_end_reason == "no_ticket"
    assert x.ended == ["no_ticket"]


def test_ticket_cannot_be_used_twice(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk)
    run(x.h.start_up())
    y_cls = type(x.h)
    y = y_cls(deps=None)
    run(y.start_up())
    assert y.guard_end_reason == "no_ticket"
    assert len(x.client.connect_kwargs) == 1


@pytest.mark.parametrize("reason", ["sleep_locked", "estop", "sleeping", "stopped"])
def test_abort_check_closes_session(env, reason):
    clk = FakeClock()
    state = {"r": None}
    script = [speech(), 1.0, speech(), 1.0]
    conn = FakeConnection(clk, script)

    def abort():
        return state["r"]

    x = make([conn], clock=clk, abort=abort)

    async def go():
        task = asyncio.create_task(x.h.start_up())
        for _ in range(30):
            await asyncio.sleep(0)
        state["r"] = reason
        await asyncio.wait_for(task, 3)

    run(go())
    assert conn.closed
    assert x.h.guard_end_reason == reason


def test_idle_signal_never_sent(env):
    clk = FakeClock()
    x = make([FakeConnection(clk, [])], clock=clk)
    run(x.h.send_idle_signal(500.0))
    assert x.h.idle_signals == 0


def test_cost_uses_mini_prices_and_ledger_settles(env):
    clk = FakeClock()
    conn = FakeConnection(clk, [speech(), done(audio_in=1000, audio_out=1000), 2.0])
    x = make([conn], clock=clk)
    run(x.h.start_up())
    expected = 1000 * 10 / 1e6 + 1000 * 20 / 1e6
    assert x.h.cumulative_cost == pytest.approx(expected)
    day = rg.Ledger(clock=lambda: 1_800_000_000.0).today()
    assert day["usd"] == pytest.approx(expected)
    assert 0 < day["seconds"] < 60  # settled from the 60 s reservation
    assert rg.active_ticket() is None


def test_usd_cap_closes_mid_session(env):
    clk = FakeClock()
    # one response worth $0.40 at mini prices: 20k audio out tokens
    conn = FakeConnection(clk, [speech(), done(audio_out=20_000)] + [speech(), 1.0] * 30)
    x = make([conn], clock=clk)
    run(x.h.start_up())
    assert x.h.guard_end_reason == "usd_cap"
    assert x.h.guard_elapsed_s < 10


def test_shutdown_cancels_backstop_and_releases(env):
    clk = FakeClock()
    conn = FakeConnection(clk, [speech()] + [speech(), 1.0] * 5)
    x = make([conn], clock=clk)

    async def go():
        task = asyncio.create_task(x.h.start_up())
        for _ in range(10):
            await asyncio.sleep(0)
        await x.h.shutdown()
        await asyncio.wait_for(task, 3)

    run(go())
    assert x.timers.timers[0].cancelled
    assert rg.active_ticket() is None


def test_guarded_class_satisfies_stock_subclass_contract_with_mini_prices(env):
    cls = gr.make_guarded_handler_class(FakeBase)
    assert cls.AUDIO_INPUT_COST_PER_1M == 10.0
    assert cls.AUDIO_OUTPUT_COST_PER_1M == 20.0
    assert cls.REFRESH_CLIENT_ON_RECONNECT is False

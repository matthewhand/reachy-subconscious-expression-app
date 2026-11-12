"""Enforcing half of the OpenAI Realtime cost guard (issue #71).

``make_guarded_handler_class(base)`` subclasses the stock
``OpenaiRealtimeHandler`` (or any class with the same shape as
``BaseRealtimeHandler``) and closes every path that could spend money:

* No session without a ticket from ``realtime_guard.authorize``. Each
  ticket opens one handler and one websocket.
* An asyncio watchdog closes the socket at the ticket limit (at most 60 s),
  after ``idle_s`` with no speech or audio in either direction, when the
  day's dollar budget is reached, or when ``_guard_abort_check`` reports
  sleep-lock, e-stop or a stop.
* A backstop ``threading.Timer`` fires at limit + 5 s, even if the event
  loop is wedged. It cancels the session from the loop thread and signals
  the end callback directly.
* No reconnect. Stock ``start_up`` retries three times; this one runs the
  session once. ``_restart_session`` is a no-op, and the client wrapper
  refuses a second ``connect``.
* Key isolation. The client is built only from ``REACHY_OPENAI_REALTIME_KEY``
  with an explicit api.openai.com base URL. Stock credential discovery and
  persistence (which writes ``OPENAI_API_KEY`` to ``.env``) never run, and
  the client exposes nothing but ``realtime.connect``.
* The model is forced to the ticket's (mini). ``max_output_tokens`` is set.
* Cost is estimated at mini prices (stock constants are for the full model).
  It is written to the ledger on release.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Callable

from . import realtime_guard as rg

log = logging.getLogger("realtime-guard")


def _default_client_factory(api_key: str, base_url: str) -> Any:
    from openai import AsyncOpenAI
    return AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)


class _GuardedRealtime:
    def __init__(self, real: Any, handler: Any) -> None:
        self._real = real
        self._h = handler

    def connect(self, **kwargs: Any) -> Any:
        h = self._h
        if h._guard_connects >= 1 or h.guard_end_reason is not None:
            log.warning("realtime guard: reconnect REFUSED (one websocket per session)")
            raise RuntimeError("realtime guard: reconnect refused")
        h._guard_connects += 1
        kwargs["model"] = h._guard_ticket.model
        kwargs.pop("extra_query", None)
        h._guard_ticket.connected = True
        log.warning("realtime guard: opening ONE OpenAI websocket model=%s limit=%.0fs",
                    kwargs["model"], h._guard_ticket.limit_s)
        return self._real.realtime.connect(**kwargs)


class _GuardedClient:
    """Exposes ``realtime.connect`` only; any other API surface is blocked."""

    def __init__(self, real: Any, handler: Any) -> None:
        self.__dict__["realtime"] = _GuardedRealtime(real, handler)

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(f"realtime guard: client.{name} is blocked")


def make_guarded_handler_class(base_cls: type) -> type:
    """Return a cost-guarded subclass of ``base_cls``."""

    class Guarded(base_cls):  # type: ignore[valid-type, misc]
        # Stock BaseRealtimeHandler.__init_subclass__ demands these in EVERY
        # subclass's own __dict__. Costs are mini prices (stock's are full-model).
        BACKEND_PROVIDER = getattr(base_cls, "BACKEND_PROVIDER", "openai")
        SAMPLE_RATE = getattr(base_cls, "SAMPLE_RATE", 24000)
        REFRESH_CLIENT_ON_RECONNECT = False
        AUDIO_INPUT_COST_PER_1M = rg.PRICES_PER_1M["audio_in"]
        AUDIO_OUTPUT_COST_PER_1M = rg.PRICES_PER_1M["audio_out"]
        TEXT_INPUT_COST_PER_1M = rg.PRICES_PER_1M["text_in"]
        TEXT_OUTPUT_COST_PER_1M = rg.PRICES_PER_1M["text_out"]
        IMAGE_INPUT_COST_PER_1M = rg.PRICES_PER_1M["image_in"]
        _guard_is_guarded = True
        _guard_clock: Callable[[], float] = staticmethod(time.monotonic)
        _guard_client_factory = staticmethod(_default_client_factory)
        _guard_abort_check: Callable[[], Any] = staticmethod(lambda: None)
        _guard_timer_factory = staticmethod(threading.Timer)
        _guard_end_callback: Callable[[str], Any] = staticmethod(lambda reason: None)
        _guard_poll_s = 0.25

        guard_end_reason: str | None = None
        guard_elapsed_s: float = 0.0
        _guard_ticket: Any = None
        _guard_connects = 0
        _guard_usd = 0.0
        _guard_t0: float | None = None
        _guard_last_activity = 0.0
        _guard_timer: Any = None
        _guard_loop: Any = None
        _guard_session_task: Any = None
        _guard_watch_task: Any = None
        _guard_end_signalled = False
        _guard_finished = False

        # ---------------------------------------------------------- spend paths
        async def _prepare_startup_credentials(self) -> None:  # never prompt / download
            return None

        def _persist_credentials_if_needed(self) -> None:  # never write keys to .env
            return None

        async def _build_realtime_client(self) -> Any:
            raise RuntimeError("realtime guard: stock client builder is blocked")

        async def _restart_session(self) -> None:
            log.warning("realtime guard: session restart REFUSED (no reconnect)")

        async def send_idle_signal(self, idle_duration: float) -> None:
            return None

        async def get_available_voices(self) -> list[str]:
            try:
                from reachy_mini_conversation_app.config import get_available_voices_for_backend
                return list(get_available_voices_for_backend("openai"))
            except Exception:
                return [self.get_current_voice()]

        def _get_session_config(self, tool_specs: Any) -> Any:
            cfg = dict(super()._get_session_config(tool_specs))
            cfg["max_output_tokens"] = rg.GuardConfig.from_env().max_output_tokens
            return cfg

        def _mark_activity(self, reason: str) -> None:
            try:
                super()._mark_activity(reason)
            finally:
                self._guard_last_activity = self._guard_clock()

        def _compute_response_cost(self, usage: Any) -> float:
            cost = rg.estimate_cost(usage)
            self._guard_usd += cost
            log.info("realtime guard: response cost $%.4f (session $%.4f)",
                     cost, self._guard_usd)
            return cost

        # ---------------------------------------------------------- lifecycle
        async def start_up(self) -> None:
            ticket = rg.claim_ticket()
            if ticket is None:
                log.warning("realtime guard: no authorised ticket; NOT connecting")
                self._guard_finish("no_ticket")
                return
            self._guard_ticket = ticket
            key = rg.realtime_key()
            if not key:
                self._guard_finish("no_key")
                return
            cfg = rg.GuardConfig.from_env()
            self.client = _GuardedClient(self._guard_client_factory(key, rg.OPENAI_BASE_URL), self)
            self._guard_loop = asyncio.get_running_loop()
            self._guard_t0 = self._guard_last_activity = self._guard_clock()
            timer = self._guard_timer_factory(ticket.limit_s + rg.BACKSTOP_GRACE_S,
                                              self._guard_backstop)
            timer.daemon = True
            timer.start()
            self._guard_timer = timer
            session = asyncio.ensure_future(self._guard_session())
            self._guard_session_task = session
            self._guard_watch_task = asyncio.ensure_future(self._guard_watch(ticket, cfg))
            try:
                await asyncio.wait({session})
            finally:
                if not session.done():  # start_up itself was cancelled
                    if self.guard_end_reason is None:
                        self.guard_end_reason = "cancelled"
                    session.cancel()
                    await self._guard_close_conn()
                self._guard_finish(self.guard_end_reason or "closed")

        async def _guard_session(self) -> None:
            try:
                await self._run_realtime_session()
            except asyncio.CancelledError:
                pass
            except self._connection_closed_errors() as e:  # type: ignore[misc]
                log.warning("realtime guard: websocket closed (%s); no reconnect", e)
            except Exception:
                log.exception("realtime guard: session error; no reconnect")
            if self.guard_end_reason is None:
                self.guard_end_reason = "closed"

        async def _guard_watch(self, ticket: Any, cfg: rg.GuardConfig) -> None:
            while True:
                if not getattr(self, "_guard_watchdog_disabled_for_test", False):
                    now = self._guard_clock()
                    reason = None
                    if now - self._guard_t0 >= ticket.limit_s:
                        reason = "max_session"
                    elif now - self._guard_last_activity >= cfg.idle_s:
                        reason = "idle"
                    elif self._guard_usd >= ticket.usd_budget:
                        reason = "usd_cap"
                    else:
                        try:
                            r = self._guard_abort_check()
                        except Exception:
                            log.debug("abort check failed", exc_info=True)
                            r = None
                        if r:
                            reason = str(r)
                    if reason:
                        await self._guard_close(reason)
                        return
                await asyncio.sleep(self._guard_poll_s)

        async def _guard_close_conn(self) -> None:
            conn = getattr(self, "connection", None)
            if conn is None:
                return
            try:
                await asyncio.wait_for(conn.close(), 2.0)
            except Exception:
                log.debug("connection close failed", exc_info=True)

        async def _guard_close(self, reason: str) -> None:
            if self.guard_end_reason is None:
                self.guard_end_reason = reason
            log.warning("realtime guard: CLOSING session (%s)", reason)
            await self._guard_close_conn()
            task = self._guard_session_task
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), 2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    task.cancel()
                except Exception:
                    pass

        def _guard_backstop(self) -> None:
            """Runs on the timer THREAD. It must not depend on the loop being healthy."""
            if self._guard_finished:
                return
            log.critical("realtime guard: BACKSTOP fired; force-ending the session")
            loop = self._guard_loop

            def _kill() -> None:
                if self.guard_end_reason is None:
                    self.guard_end_reason = "backstop"
                conn = getattr(self, "connection", None)
                if conn is not None:
                    try:
                        asyncio.ensure_future(conn.close())
                    except Exception:
                        pass
                task = self._guard_session_task
                if task is not None and not task.done():
                    task.cancel()

            try:
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(_kill)
            except Exception:
                log.exception("backstop could not reach the loop")
            self._guard_signal_end("backstop")

        def _guard_signal_end(self, reason: str) -> None:
            if self._guard_end_signalled:
                return
            self._guard_end_signalled = True
            try:
                self._guard_end_callback(reason)
            except Exception:
                log.exception("realtime guard end callback failed")

        def _guard_finish(self, reason: str) -> None:
            if self._guard_finished:
                return
            self._guard_finished = True
            if self.guard_end_reason is None:
                self.guard_end_reason = reason
            if self._guard_timer is not None:
                try:
                    self._guard_timer.cancel()
                except Exception:
                    pass
            w = self._guard_watch_task
            if w is not None and not w.done():
                w.cancel()
            if self._guard_t0 is not None:
                self.guard_elapsed_s = self._guard_clock() - self._guard_t0
            if self._guard_ticket is not None:
                rg.release(self._guard_ticket,
                           used_s=self.guard_elapsed_s if self._guard_ticket.connected else 0.0,
                           usd=self._guard_usd)
            log.warning("realtime guard: session ENDED reason=%s elapsed=%.1fs est=$%.4f",
                        self.guard_end_reason, self.guard_elapsed_s, self._guard_usd)
            self._guard_signal_end(self.guard_end_reason)

        async def shutdown(self) -> None:
            if self.guard_end_reason is None and self._guard_ticket is not None:
                self.guard_end_reason = "shutdown"
            try:
                await super().shutdown()
            finally:
                if self._guard_timer is not None:
                    try:
                        self._guard_timer.cancel()
                    except Exception:
                        pass

    Guarded.__name__ = f"Guarded{base_cls.__name__}"
    Guarded.__qualname__ = Guarded.__name__
    return Guarded

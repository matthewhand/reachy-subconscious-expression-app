"""Surface enabled MCP bridges to the LIVE realtime conversation (M97).

Until now the MCP machinery (M29.x registry + :mod:`..mcp_launch` + the
:mod:`..llm.llm_harness` ``_open_mcp_bridge`` / ``_MCPProxyTool`` plumbing) only ran
from the offline test harness. The folded conversation model could *talk* but
could not actuate anything in the home: enabling the Home Assistant bridge in
the WebUI changed the system prompt addendum (M29.1) but added no callable
tools to the realtime session.

M97 closes that: for every **enabled** bridge in the registry we open it, list
its tools, apply the bridge's M29.3 TOOL_WHITELIST, and wrap each remote tool as
a conv duck-typed tool installed into the conv tool registry for the session.
The voice model can then call e.g. ``home_assistant_post_services_by_domain_by_service``
to turn on a light or set a thermostat mid-conversation. The user has explicitly
authorised real WRITE actuation (lights / climate / locks) by the voice model.

Default ON; one master toggle (:mod:`conv_mcp_settings`) disables it entirely.

Event-loop / lifecycle design (the crux)
-----------------------------------------
MCP stdio sessions are anyio async context managers: the ``stdio_client`` and
``ClientSession`` must be entered AND exited on the *same* event loop, and that
loop must stay alive for the whole session (a slow ``call_tool`` awaits on it).
The conv realtime loop is captured only lazily (M20 ``HandlerCapture`` records
it when ``start_up`` runs), and ``install_mcp_tools`` is called *before* conv
spins that loop up. Hosting the sessions on the conv loop would also mean a slow
Home Assistant call could stall audio.

So this installer owns a **dedicated MCP-host thread + event loop**
(:class:`MCPHost`). All bridge open/list/teardown and every ``call_tool`` run on
THAT loop, entirely off the conv loop:

  * ``MCPHost.start()`` spins the daemon thread, then runs one coroutine on the
    host loop that opens every enabled bridge inside a single
    :class:`~contextlib.AsyncExitStack` (reusing :func:`..llm.llm_harness._open_mcp_bridge`),
    collecting the resulting ``_MCPProxyTool``s. A bridge that fails to launch /
    list is logged with a WARN and SKIPPED — the others still install.
  * Each remote tool is wrapped in a :class:`_ConvMCPTool` whose async
    ``__call__`` runs on the **conv** loop (conv's ``_dispatch_tool_call`` awaits
    it there) and proxies the actual MCP call onto the host loop via
    ``run_coroutine_threadsafe``, awaited with a bounded timeout
    (``REACHY_MCP_TOOL_TIMEOUT_S``, default 30s). So a wedged HA call can never
    block the conv loop / audio, and can never run past the timeout.
  * ``MCPHost.close()`` schedules ``stack.aclose()`` on the host loop (closes
    sessions + terminates the uvx subprocesses — no zombies), then stops the
    loop and joins the thread. No leaked AsyncExitStack, no leaked subprocess.

Tool names are NAMESPACED by bridge id (``home_assistant_get_states``,
``home_assistant_post_services_by_domain_by_service``, …) so two bridges can't
collide and the model gets clear, self-describing names.

Safety posture
--------------
Best-effort + failure-isolated, end to end:
  * the master toggle off ⇒ install is a no-op (kill switch).
  * a bridge that fails to launch/list is skipped with a WARN, never raising.
  * a tool-call error or timeout returns an ``{"error": …}`` dict (never raises
    into conv's dispatch — though conv's own dispatch also catches).
  * a bounded per-call timeout so a slow HA call can't wedge the session.
  * ``install_mcp_tools`` and ``remove_mcp_tools`` never raise.

Installed at the same loose registry seam as the other conv-side tools (sleep /
agent / camera / silence / introspection / guide): mutate conv's two registry
globals for the session, restore them from an opaque token after — never edit
the vendor package.

  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute.
  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the model.

This module imports cleanly without the conv app or a live MCP server installed
and is unit-testable against a fake ``core_tools`` and a fake bridge-open.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
from contextlib import AsyncExitStack
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("conscious.conv_mcp")

# Default ceiling on how long one MCP tool call may take before we give the
# model an error dict back. Generous enough for a real Home Assistant round-trip
# over the LAN, bounded so a slow/wedged call can never stall the realtime
# session. Overridable via REACHY_MCP_TOOL_TIMEOUT_S.
DEFAULT_TOOL_TIMEOUT_S = 30.0

# Separator between the bridge id and the remote tool name in the namespaced
# conv tool name (home_assistant + get_states -> home_assistant_get_states).
_NS_SEP = "_"

# Realtime/Chat function names accept letters, digits, _ and -; remote tool
# names are usually already clean, but a custom bridge could expose odd ones,
# so we sanitise to keep the realtime API's 400-on-bad-name from aborting the
# whole tools array.
_NAME_SANITISE_RE = re.compile(r"[^A-Za-z0-9_-]")


def _tool_timeout_s() -> float:
    """Per-call ceiling. Env REACHY_MCP_TOOL_TIMEOUT_S overrides the default."""
    raw = os.environ.get("REACHY_MCP_TOOL_TIMEOUT_S")
    if not raw:
        return DEFAULT_TOOL_TIMEOUT_S
    try:
        val = float(raw)
        return val if val > 0 else DEFAULT_TOOL_TIMEOUT_S
    except (TypeError, ValueError):
        log.warning("REACHY_MCP_TOOL_TIMEOUT_S=%r not numeric; using %.0f",
                    raw, DEFAULT_TOOL_TIMEOUT_S)
        return DEFAULT_TOOL_TIMEOUT_S


def namespaced_name(bridge_id: str, remote_name: str) -> str:
    """Namespace ``remote_name`` under ``bridge_id`` for a collision-free,
    self-describing conv tool name (``home_assistant_get_states``).

    Sanitised to the realtime-API-safe charset and clipped to 64 chars (the
    OpenAI function-name limit), trimming the *remote* part so the bridge
    prefix stays intact and recognisable.
    """
    bridge = _NAME_SANITISE_RE.sub("_", str(bridge_id))
    remote = _NAME_SANITISE_RE.sub("_", str(remote_name))
    name = f"{bridge}{_NS_SEP}{remote}"
    if len(name) > 64:
        keep = 64 - len(bridge) - len(_NS_SEP)
        if keep < 1:  # pathological bridge id; just clip the whole thing
            return name[:64]
        # Reserve a short stable hash so two distinct remote names sharing the
        # first `keep` chars don't clip to the SAME namespaced name (which would
        # shadow one tool + trip the realtime API name-collision check, 400-ing
        # the whole tools array).
        if keep > 5:
            h = hashlib.sha1(remote.encode("utf-8")).hexdigest()[:4]
            name = f"{bridge}{_NS_SEP}{remote[:keep - 5]}_{h}"
        else:
            name = f"{bridge}{_NS_SEP}{remote[:keep]}"
    return name


class _ConvMCPTool:
    """A conv-compatible tool wrapping one remote MCP tool, namespaced by bridge.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` for the advertised tool list —
    without importing conv's abstract base, so this module stays import-safe.

    ``__call__`` runs on the **conv** event loop (that's where conv's
    ``_dispatch_tool_call`` awaits tools). The underlying ``_MCPProxyTool`` /
    its ``ClientSession`` live on the **MCP-host** loop, so we trampoline the
    call across threads with ``run_coroutine_threadsafe`` and await the future
    with a bounded timeout — keeping all MCP I/O off the conv loop so audio
    keeps flowing and a wedged call can't stall the session.
    """

    def __init__(
        self,
        *,
        name: str,
        proxy: Any,           # llm_harness._MCPProxyTool
        host: "MCPHost",
        bridge_id: str,
        timeout_s: Optional[float] = None,
    ) -> None:
        self.name = name
        self.description = getattr(proxy, "description", "") or ""
        self.parameters_schema = (
            getattr(proxy, "parameters_schema", None)
            or {"type": "object", "properties": {}}
        )
        self._proxy = proxy
        self._host = host
        self._bridge_id = bridge_id
        self._timeout_s = timeout_s

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        timeout = self._timeout_s if self._timeout_s is not None else _tool_timeout_s()
        log.info("MCP tool call: %s args=%s", self.name, sorted(kwargs))
        try:
            # The proxy's __call__ talks to its ClientSession, which is bound to
            # the host loop — run it there and await the cross-thread future.
            result = await self._host.run_on_host(
                self._proxy(deps, **kwargs), timeout=timeout
            )
        except asyncio.TimeoutError:
            log.warning("MCP tool %s timed out after %.0fs", self.name, timeout)
            return {
                "error": (
                    f"the {self._bridge_id} action timed out after {timeout:.0f}s"
                ),
                "tool": self.name,
                "timed_out": True,
            }
        except Exception as e:  # noqa: BLE001 — never raise into conv dispatch
            log.exception("MCP tool %s raised", self.name)
            return {
                "error": f"{type(e).__name__}: {e}",
                "tool": self.name,
            }
        return result


# ``(stack, bridge_id) -> awaitable[list[_MCPProxyTool]]`` — injectable so tests
# never spawn uvx. Defaults to the real llm_harness bridge-open.
BridgeOpener = Callable[[AsyncExitStack, str], Any]


def _default_bridge_opener(stack: AsyncExitStack, bridge_id: str):
    """Reuse :func:`..llm.llm_harness._open_mcp_bridge` (no MCP reimplementation)."""
    from ..llm.llm_harness import _open_mcp_bridge
    return _open_mcp_bridge(stack, bridge_id)


class MCPHost:
    """Owns a dedicated thread + event loop hosting every opened MCP session.

    One :class:`~contextlib.AsyncExitStack` holds all the bridges; the loop
    stays alive for the session so ``call_tool``s can await on it. Teardown is
    deterministic and leak-free: ``aclose()`` the stack on the host loop (closes
    sessions + terminates subprocesses), then stop the loop and join the thread.
    """

    def __init__(
        self,
        bridge_ids: List[str],
        *,
        opener: Optional[BridgeOpener] = None,
        setup_timeout_s: float = 60.0,
        close_timeout_s: float = 20.0,
    ) -> None:
        self._bridge_ids = list(bridge_ids)
        self._opener = opener or _default_bridge_opener
        self._setup_timeout_s = setup_timeout_s
        self._close_timeout_s = close_timeout_s
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stack: Optional[AsyncExitStack] = None
        # bridge_id -> list[_MCPProxyTool] that opened successfully.
        self.opened: Dict[str, List[Any]] = {}
        # bridge_ids that failed to open/list (skipped). Diagnostics + tests.
        self.failed: List[str] = []

    # ---- thread / loop plumbing ------------------------------------------

    def _run_loop(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        ready.set()
        try:
            loop.run_forever()
        finally:
            # Drain anything still pending after run_forever returns, then close.
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                log.debug("host loop shutdown_asyncgens failed", exc_info=True)
            loop.close()

    def _start_thread(self) -> None:
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop, args=(ready,),
            name="mcp-host-loop", daemon=True,
        )
        self._thread.start()
        ready.wait(timeout=5.0)

    async def run_on_host(self, coro, *, timeout: float):
        """Await ``coro`` (created for the host loop) from the CONV loop.

        Trampolines through ``run_coroutine_threadsafe`` so the host loop runs
        the MCP I/O; the conv coroutine just awaits the resulting future,
        bounded by ``timeout``. On timeout the host-side task is cancelled so a
        wedged call doesn't keep running. Raises :class:`asyncio.TimeoutError`
        on timeout (the caller maps it to an error dict).
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("MCP host loop is not running")
        cfut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(cfut), timeout)
        except asyncio.TimeoutError:
            cfut.cancel()  # stop the host-side task; don't leak a running call
            raise

    # ---- setup -----------------------------------------------------------

    async def _setup(self) -> None:
        """Open every bridge inside one stack on the host loop. Failure-isolated
        per bridge: one bad bridge is logged + skipped, the rest still open."""
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()
        for bridge_id in self._bridge_ids:
            try:
                # Per-bridge timeout so ONE wedged bridge (HA unreachable / slow
                # stdio handshake) is cancelled IN THIS task — anyio then runs
                # stdio_client's cancel handling that terminates the uvx
                # subprocess — instead of hanging the whole setup. A
                # fut.result() timeout in start() cannot cancel a task, so
                # without this a wedged bridge leaked the uvx process + a
                # pending task (contradicting the module's no-zombie guarantee).
                tools = await asyncio.wait_for(
                    self._opener(self._stack, bridge_id),
                    timeout=self._setup_timeout_s)
            except FileNotFoundError as e:  # launcher missing: config error
                self.failed.append(bridge_id)
                log.error("%s; bridge skipped (conv unaffected)", e)
                continue
            except asyncio.TimeoutError:
                self.failed.append(bridge_id)
                log.warning("MCP bridge %r did not open within %.0fs; "
                            "skipped (conv unaffected)", bridge_id,
                            self._setup_timeout_s)
                continue
            except Exception:
                self.failed.append(bridge_id)
                log.warning("MCP bridge %r failed to open/list; skipped "
                            "(conv unaffected)", bridge_id, exc_info=True)
                continue
            self.opened[bridge_id] = list(tools or [])
            log.info("MCP bridge %r opened: %d tools", bridge_id,
                     len(self.opened[bridge_id]))

    def start(self) -> None:
        """Spin the host loop and open every bridge. Raises only on a total
        host-loop failure; per-bridge failures are absorbed into ``failed``."""
        self._start_thread()
        if self._loop is None:
            raise RuntimeError("MCP host loop failed to start")
        fut = asyncio.run_coroutine_threadsafe(self._setup(), self._loop)
        # _setup bounds EACH bridge by setup_timeout_s and never re-raises per
        # bridge, so it completes in ~N*setup_timeout_s worst case. This outer
        # wait is a hard backstop; if it ever fires, cancel the setup task so a
        # half-open stack can't leak.
        backstop = self._setup_timeout_s * max(1, len(self._bridge_ids)) + 5.0
        try:
            fut.result(timeout=backstop)
        except Exception:
            fut.cancel()
            log.warning("MCP host setup exceeded %.0fs backstop — cancelled "
                        "(conv unaffected)", backstop, exc_info=True)

    def conv_tools(self, *, timeout_s: Optional[float] = None) -> List[_ConvMCPTool]:
        """Wrap every opened remote tool as a namespaced conv tool."""
        out: List[_ConvMCPTool] = []
        for bridge_id, proxies in self.opened.items():
            for proxy in proxies:
                out.append(_ConvMCPTool(
                    name=namespaced_name(bridge_id, proxy.name),
                    proxy=proxy,
                    host=self,
                    bridge_id=bridge_id,
                    timeout_s=timeout_s,
                ))
        return out

    # ---- teardown --------------------------------------------------------

    def close(self) -> None:
        """Tear down every bridge and stop the host loop+thread (leak-free).

        ``aclose()`` the stack ON the host loop (anyio requires enter+exit on
        the same loop) — that closes the sessions and terminates the uvx
        subprocesses — then stop ``run_forever`` and join the thread. Every
        step is best-effort so a hung bridge can't block teardown forever (the
        join is bounded and the thread is a daemon)."""
        loop = self._loop
        if loop is not None and not loop.is_closed() and self._stack is not None:
            stack = self._stack

            async def _aclose() -> None:
                try:
                    await stack.aclose()
                except Exception:
                    log.warning("MCP stack aclose failed (non-fatal)",
                                exc_info=True)

            try:
                fut = asyncio.run_coroutine_threadsafe(_aclose(), loop)
                fut.result(timeout=self._close_timeout_s)
            except Exception:
                log.warning("MCP host teardown timed out / failed (non-fatal); "
                            "stopping loop anyway", exc_info=True)
        self._stack = None
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                log.debug("host loop.stop schedule failed", exc_info=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=self._close_timeout_s + 5.0)
        self._thread = None
        self._loop = None


def _enabled_bridge_ids(registry: Any = None) -> List[str]:
    """Ids of the registry's ENABLED bridges (best-effort, never raises)."""
    try:
        if registry is None:
            from ..integrations.mcp_registry import MCPRegistry
            registry = MCPRegistry()
        return [s.id for s in registry.list_enabled()]
    except Exception:
        log.warning("MCP registry enumerate failed — no bridges surfaced",
                    exc_info=True)
        return []


def install_mcp_tools(
    *,
    registry: Any = None,
    opener: Optional[BridgeOpener] = None,
    timeout_s: Optional[float] = None,
):
    """Open every enabled MCP bridge and add its (namespaced) tools to conv.

    Gated on the M97 master toggle (:func:`conv_mcp_settings.enabled`, default
    ON): when off, this is a no-op returning ``None`` — no bridge is opened, no
    subprocess spawned, no tool advertised.

    Returns an opaque restore token ``(host, saved_tools, saved_specs)`` for
    :func:`remove_mcp_tools`, or ``None`` when the feature is off / disabled,
    conv's tool module can't be imported, no bridges are enabled, or nothing
    opened (best-effort — must never block the conv loop). Never raises.
    """
    try:
        from ..core.processing_scope import allows
        if not allows("mcp", "lan") and not allows("mcp", "cloud"):
            log.info("MCP-in-conversation skipped (processing_scope=device)")
            return None
    except Exception:
        log.debug("processing_scope MCP gate failed; proceeding",
                  exc_info=True)
    try:
        from . import conv_mcp_settings
        if not conv_mcp_settings.enabled():
            log.info("MCP-in-conversation disabled by toggle — install skipped")
            return None
    except Exception:
        log.debug("MCP toggle read failed; proceeding (default-on)",
                  exc_info=True)

    bridge_ids = _enabled_bridge_ids(registry)
    if not bridge_ids:
        log.info("no enabled MCP bridges — nothing to surface to conv")
        return None

    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — MCP-tool install skipped",
                  exc_info=True)
        return None

    host = MCPHost(bridge_ids, opener=opener)
    try:
        host.start()
    except Exception:
        log.exception("MCP host failed to start (non-fatal); tearing down")
        try:
            host.close()
        except Exception:
            log.debug("MCP host close after failed start failed", exc_info=True)
        return None

    try:
        conv_tools = host.conv_tools(timeout_s=timeout_s)
        if not conv_tools:
            log.info("MCP bridges opened but exposed no tools (failed=%s) — "
                     "nothing to install", host.failed)
            host.close()
            return None
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        new_names = {t.name for t in conv_tools}
        # Replace any stale specs/entries of the same names, then add fresh ones.
        merged_tools = {
            k: v for k, v in core.ALL_TOOLS.items() if k not in new_names
        }
        for t in conv_tools:
            merged_tools[t.name] = t
        merged_specs = [
            s for s in core.ALL_TOOL_SPECS if s.get("name") not in new_names
        ]
        merged_specs.extend(t.spec() for t in conv_tools)
        core.ALL_TOOLS = merged_tools
        core.ALL_TOOL_SPECS = merged_specs
        log.info("installed %d MCP conv tool(s) from %d bridge(s) "
                 "(failed=%s); tools now: %s",
                 len(conv_tools), len(host.opened), host.failed,
                 sorted(core.ALL_TOOLS))
        return (host, saved_tools, saved_specs)
    except Exception:
        log.exception("MCP-tool install failed (non-fatal); tearing down host")
        try:
            host.close()
        except Exception:
            log.debug("MCP host close after failed install failed", exc_info=True)
        return None


def remove_mcp_tools(token) -> None:
    """Restore conv's registry and tear down every opened bridge.

    Safe with ``None``. Restores the two registry globals, then closes the
    host (sessions + subprocesses + the host loop/thread) — no zombie uvx, no
    leaked AsyncExitStack. Best-effort: every failure is swallowed so teardown
    never disturbs the conv loop's own shutdown.
    """
    if token is None:
        return
    host: Optional[MCPHost] = None
    try:
        host, saved_tools, saved_specs = token
        try:
            import reachy_mini_conversation_app.tools.core_tools as core
            core.ALL_TOOLS = saved_tools
            core.ALL_TOOL_SPECS = saved_specs
            log.info("removed MCP conv tools (registry restored)")
        except Exception:
            log.debug("MCP-tool registry restore failed (non-fatal)",
                      exc_info=True)
    except Exception:
        log.debug("MCP-tool token unpack failed (non-fatal)", exc_info=True)
    # Tear the host down LAST and always, even if the registry restore above
    # blew up — the subprocesses are the heavy thing we must never leak.
    if host is not None:
        try:
            host.close()
        except Exception:
            log.debug("MCP host close failed (non-fatal)", exc_info=True)

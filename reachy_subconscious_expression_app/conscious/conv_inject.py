"""Conv-side consumer of the conv-inject inbox (M20 close-out).

Two production writers already feed the inbox
(``agents.completion_handler.CONV_INJECT_FILE``, a flock'd JSONL file):

  * ``agents/completion_handler._inject_into_live_conv`` — M34 agent
    completions routed at a finished run while the conv app is alive; and
  * ``POST /simulate/text`` (M71) — the WebUI "send text" button, which writes
    ``role:"user"`` lines so an operator can drive a live query without
    speaking.

Until now NOTHING ever read the file ("the folded/vendor app … never reads
this inbox"), so all of that was dead end-to-end. This module is the missing
reader, run for the lifetime of a folded conv session:

  * :class:`HandlerCapture` + :func:`wrap_handler_class` grab the live vendor
    realtime handler the moment conv constructs it. Same loose seam philosophy
    as ``ConvMovementBridge`` / M79's tool strip: ``ConvManager`` pre-imports
    the two handler modules (a cost ``conv_run`` would pay seconds later
    anyway — the import is cached) and swaps each class for a factory that
    builds the REAL instance, registers it, and wraps its ``start_up`` so the
    realtime event loop is recorded the moment the session spins up. Restored
    LIFO on teardown; never edits the vendor package.
  * :class:`ConvInjectReader` is a daemon thread that polls the inbox
    (``stop_event.wait(interval)`` — no busy spin), starting from the file's
    EOF at session start so lines queued while no conversation was live are
    NOT replayed into the new session (offline delivery is the notification
    queue's job). While a live realtime channel exists it (a) stamps the
    ``CONV_ALIVE_FILE`` heartbeat — the signal ``completion_handler`` and the
    M48 drainer key routing off, previously unwired in folded mode — and
    (b) drains new complete lines under the writers' ``fcntl.flock`` and
    truncates the inbox (consume semantics; also keeps the writer's M24
    front-trim from ever shrinking the file under our read offset).
  * Each line is injected on the conv loop via
    ``asyncio.run_coroutine_threadsafe``: ``role:"system"`` becomes a passive
    conversation context item; ``role:"user"`` becomes a user turn AND
    triggers a model response — the same
    ``connection.conversation.item.create`` + ``response.create`` calls the
    vendor's own tool-result path uses (via ``_safe_response_create``, the
    serialized sender that respects the one-active-response rule). On the
    Gemini backend the equivalent ``session.send_realtime_input(text=…)``
    (the vendor's idle-signal call) is used.

Failure isolation contract: a malformed line, a read error, or an injection
error is logged and skipped — it can never kill the reader, and the reader
(a daemon thread that talks to conv only through the public asyncio API) can
never kill the conv loop. ``stop()`` is prompt and clean (event + join).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Tuple

log = logging.getLogger("conscious.conv_inject")

# How often the reader polls the inbox. Same order of magnitude as the other
# file-seam pollers (guardian request file, conv-activity freshness checks).
DEFAULT_POLL_INTERVAL_S = 0.7

# Ceiling on waiting for one injection coroutine to land on the conv loop.
# Generous — item.create is a single websocket send — but bounded so a wedged
# connection can't stall the reader forever.
INJECT_RESULT_TIMEOUT_S = 15.0

# Safety valve: never flood the realtime session. If a single drain returns
# more than this many lines (e.g. a burst queued while the connection was
# down), only the NEWEST are injected and the overflow is logged + dropped.
MAX_BATCH_LINES = 20

# The two vendor realtime handler classes (module name, class name). The
# modules are imported by ``ConvManager._load_handler_modules`` (a test seam),
# not here, so this module stays import-light.
HANDLER_MODULE_CLASSES = (
    ("reachy_mini_conversation_app.openai_realtime", "OpenaiRealtimeHandler"),
    ("reachy_mini_conversation_app.gemini_live", "GeminiLiveHandler"),
    ("reachy_subconscious_expression_app.conversation.huggingface_realtime", "HuggingFaceRealtimeHandler"),
    ("reachy_subconscious_expression_app.conversation.local_pipeline", "LocalPipelineHandler"),
)

# Tag + stash attributes on our capturing factory so install is idempotent and
# remove can always recover the genuine vendor class (the conv_prompt pattern).
_CAPTURE_TAG = "_reachy_inject_capture"
_ORIGINAL_ATTR = "_reachy_inject_capture_original"

# Gemini has no first-class system-role context item over the live API; the
# vendor's own out-of-band notes (idle signals) are sent as prefixed realtime
# text, so a system-role inject follows the same convention.
GEMINI_SYSTEM_PREFIX = (
    "[Context update — background information for you; do not respond aloud "
    "unless it is clearly relevant] "
)


def live_channel(handler: Any) -> Any:
    """The handler's live realtime channel, or ``None``.

    OpenAI handler exposes ``connection`` (AsyncRealtimeConnection); Gemini
    exposes ``session`` (google.genai live session). Both are ``None`` until
    connected and reset to ``None`` on close, so non-None == live.
    """
    conn = getattr(handler, "connection", None)
    if conn is not None:
        return conn
    return getattr(handler, "session", None)


async def inject_into_session(handler: Any, role: str, text: str) -> None:
    """Inject ``text`` into the handler's live realtime session.

    ``role == "system"`` adds a passive conversation context item; ``"user"``
    adds a user turn and triggers a model response (the M71 send-text
    contract). Raises if no live channel — the caller treats that as a
    delivery failure and logs it.
    """
    conn = getattr(handler, "connection", None)
    if conn is not None:  # OpenAI realtime
        await conn.conversation.item.create(
            item={
                "type": "message",
                "role": "user" if role == "user" else "system",
                "content": [{"type": "input_text", "text": text}],
            },
        )
        if role == "user":
            # Prefer the vendor's serialized sender (one-active-response rule);
            # fall back to a plain response.create on older handler versions.
            safe = getattr(handler, "_safe_response_create", None)
            if callable(safe):
                await safe()
            else:
                await conn.response.create()
        return
    sess = getattr(handler, "session", None)
    if sess is not None:  # Gemini live
        if role == "user":
            await sess.send_realtime_input(text=text)
        else:
            await sess.send_realtime_input(text=GEMINI_SYSTEM_PREFIX + text)
        return
    raise RuntimeError("no live realtime channel to inject into")


class HandlerCapture:
    """Thread-safe slot holding the live conv handler + its event loop.

    ``register`` is called by the capturing factory the moment conv constructs
    its realtime handler (main thread); the loop is recorded later, when the
    conv loop actually awaits ``start_up`` (we wrap it per-instance). The
    reader thread polls :meth:`target` and only gets a hit when handler, loop
    AND a live channel all exist.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handler: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def register(self, handler: Any) -> None:
        with self._lock:
            self._handler = handler
            self._loop = None  # stale loop from a previous handler is useless
        try:
            orig_start_up = handler.start_up
            capture = self

            async def _capturing_start_up(*args: Any, **kwargs: Any) -> Any:
                try:
                    capture._set_loop(asyncio.get_running_loop())
                except Exception:  # pragma: no cover - defensive
                    pass
                return await orig_start_up(*args, **kwargs)

            handler.start_up = _capturing_start_up
        except Exception:
            log.debug("start_up wrap failed — inject delivery stays disabled",
                      exc_info=True)

    def _set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    def target(self) -> Optional[Tuple[Any, asyncio.AbstractEventLoop]]:
        """``(handler, loop)`` when injection can be attempted, else ``None``."""
        with self._lock:
            handler, loop = self._handler, self._loop
        if handler is None or loop is None or loop.is_closed():
            return None
        if live_channel(handler) is None:
            return None
        return handler, loop


def wrap_handler_class(module: Any, class_name: str,
                       capture: HandlerCapture):
    """Swap ``module.<class_name>`` for a factory that registers instances.

    Idempotent (a stale wrapper is unwrapped to the true vendor class before
    re-wrapping, never nesting). Returns a restore token
    ``(module, class_name, original)`` or ``None`` when the attribute is
    missing.
    """
    current = getattr(module, class_name, None)
    if current is None:
        return None
    real = (getattr(current, _ORIGINAL_ATTR, current)
            if getattr(current, _CAPTURE_TAG, False) else current)

    def _factory(*args: Any, **kwargs: Any) -> Any:
        handler = real(*args, **kwargs)
        try:
            capture.register(handler)
        except Exception:
            log.debug("handler capture failed (non-fatal)", exc_info=True)
        return handler

    _factory.__name__ = getattr(real, "__name__", class_name)
    setattr(_factory, _CAPTURE_TAG, True)
    setattr(_factory, _ORIGINAL_ATTR, real)
    setattr(module, class_name, _factory)
    return (module, class_name, real)


class ConvInjectReader(threading.Thread):
    """Daemon thread tailing the conv-inject inbox into the live session."""

    def __init__(self, capture: HandlerCapture, *,
                 path: Path | None = None,
                 alive_path: Path | None = None,
                 poll_interval_s: float = DEFAULT_POLL_INTERVAL_S) -> None:
        super().__init__(name="conv-inject-reader", daemon=True)
        self.capture = capture
        self._explicit_path = Path(path) if path is not None else None
        self._explicit_alive = Path(alive_path) if alive_path is not None else None
        self.poll_interval_s = max(0.02, float(poll_interval_s))
        self._stop_evt = threading.Event()
        self._offset = 0
        self._offset_captured = False
        # Diagnostics (also asserted by tests).
        self.delivered = 0
        self.malformed = 0
        self.errors = 0
        self.dropped = 0

    # Paths resolve LAZILY through completion_handler so test monkeypatches of
    # CONV_INJECT_FILE / CONV_ALIVE_FILE are honored at read time.
    def _path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        from ..agents import completion_handler as ch
        return ch.CONV_INJECT_FILE

    def _alive_path(self) -> Path:
        if self._explicit_alive is not None:
            return self._explicit_alive
        from ..agents import completion_handler as ch
        return ch.CONV_ALIVE_FILE

    def _capture_initial_offset(self) -> None:
        """Seek to the inbox's current end so we never replay lines that predate
        this reader. Captured EAGERLY in start() (on the caller's thread) so a
        caller that writes to the inbox immediately after start() is never raced
        by the worker thread's startup — under load the freshly-spawned thread
        can be scheduled after those writes and would otherwise seek past them.
        Behavior-preserving: same offset, just captured a hair earlier."""
        try:
            self._offset = self._path().stat().st_size
        except Exception:
            self._offset = 0  # missing/unreadable file == empty inbox
        self._offset_captured = True

    def start(self) -> None:  # noqa: D102
        self._capture_initial_offset()
        super().start()

    def stop(self, join_timeout_s: float = 5.0) -> None:
        """Signal the loop to exit and wait for it (clean session teardown)."""
        self._stop_evt.set()
        if self.is_alive():
            self.join(join_timeout_s)

    # ---- thread body ------------------------------------------------------

    def run(self) -> None:  # noqa: D102 - documented on the class
        try:
            if not self._offset_captured:
                self._capture_initial_offset()
            log.info("conv-inject reader started (inbox=%s, from byte %d)",
                     self._path(), self._offset)
            while not self._stop_evt.wait(self.poll_interval_s):
                self._tick()
            log.info("conv-inject reader stopped (delivered=%d malformed=%d "
                     "errors=%d dropped=%d)", self.delivered, self.malformed,
                     self.errors, self.dropped)
        except Exception:  # pragma: no cover - belt and braces
            log.exception("conv-inject reader crashed; conv loop unaffected")

    def _tick(self) -> None:
        try:
            target = self.capture.target()
        except Exception:
            log.debug("capture.target() failed (non-fatal)", exc_info=True)
            return
        if target is None:
            # No live session yet (or it just dropped): leave the inbox alone
            # so nothing queued now is lost — it is delivered on reconnect.
            return
        self._touch_alive()
        try:
            lines = self._drain_new_lines()
        except Exception:
            log.warning("inject inbox read failed (non-fatal)", exc_info=True)
            return
        if not lines:
            return
        if len(lines) > MAX_BATCH_LINES:
            overflow = len(lines) - MAX_BATCH_LINES
            self.dropped += overflow
            log.warning("inject inbox burst: dropping %d oldest of %d lines",
                        overflow, len(lines))
            lines = lines[-MAX_BATCH_LINES:]
        handler, loop = target
        for raw in lines:
            if self._stop_evt.is_set():
                return
            self._deliver(raw, handler, loop)

    def _touch_alive(self) -> None:
        """Stamp the conv-alive heartbeat (M34/M48 routing signal).

        Stamped only while a live channel exists — the moment the heartbeat
        means anything ("inject here and a human will hear it"). Best-effort.
        """
        try:
            self._alive_path().touch()
        except Exception:
            log.debug("conv-alive touch failed (non-fatal)", exc_info=True)

    def _drain_new_lines(self) -> list[str]:
        """Read new complete lines and truncate the inbox, under the writers'
        flock so a concurrent append/trim can't interleave with the drain."""
        path = self._path()
        try:
            f = path.open("rb+")
        except FileNotFoundError:
            self._offset = 0
            return []
        try:
            import fcntl as _fcntl
        except ImportError:  # pragma: no cover - non-Linux
            _fcntl = None
        with f:
            if _fcntl is not None:
                try:
                    _fcntl.flock(f, _fcntl.LOCK_EX)
                except Exception:
                    pass
            try:
                f.seek(0, 2)
                size = f.tell()
                if size < self._offset:
                    # Truncated/rotated under us (or the writer's M24 trim
                    # fired on a backlog): restart from the top — the batch
                    # cap above bounds any replay.
                    self._offset = 0
                f.seek(self._offset)
                data = f.read()
                f.seek(0)
                f.truncate(0)
                self._offset = 0
            finally:
                if _fcntl is not None:
                    try:
                        _fcntl.flock(f, _fcntl.LOCK_UN)
                    except Exception:
                        pass
        text = data.decode("utf-8", errors="replace")
        return [ln for ln in (line.strip() for line in text.splitlines()) if ln]

    def _deliver(self, raw: str, handler: Any,
                 loop: asyncio.AbstractEventLoop) -> None:
        """Parse one JSONL line and inject it. Logs + continues on ANY failure."""
        try:
            obj = json.loads(raw)
        except Exception:
            self.malformed += 1
            log.warning("skipping malformed inject line: %.120r", raw)
            return
        if not isinstance(obj, dict):
            self.malformed += 1
            log.warning("skipping non-object inject line: %.120r", raw)
            return
        content = obj.get("content")
        if not isinstance(content, str) or not content.strip():
            self.malformed += 1
            log.warning("skipping inject line without text content: %.120r", raw)
            return
        role = obj.get("role")
        role = role.strip().lower() if isinstance(role, str) else "system"
        if role not in ("user", "system"):
            role = "system"
        try:
            future = asyncio.run_coroutine_threadsafe(
                inject_into_session(handler, role, content), loop)
            future.result(timeout=INJECT_RESULT_TIMEOUT_S)
        except Exception:
            self.errors += 1
            log.warning("inject delivery failed (role=%s, %d chars) — "
                        "continuing", role, len(content), exc_info=True)
            return
        self.delivered += 1
        log.info("injected %s-role line into live conv (%d chars)",
                 role, len(content))


def install_inject_reader(
    handler_modules: Iterable[Tuple[Any, str]] | None,
    *,
    path: Path | None = None,
    alive_path: Path | None = None,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
):
    """Wrap the given handler classes for capture and start the reader.

    ``handler_modules`` is a sequence of ``(module, class_name)`` pairs —
    ``ConvManager._load_handler_modules()`` supplies the vendor's two realtime
    handler modules in production; tests supply fakes. Returns an opaque token
    for :func:`remove_inject_reader`, or ``None`` on failure (best-effort —
    must never block the conv loop).
    """
    try:
        capture = HandlerCapture()
        wrap_tokens = []
        for module, class_name in (handler_modules or ()):
            try:
                token = wrap_handler_class(module, class_name, capture)
            except Exception:
                token = None
                log.debug("handler wrap failed for %s (non-fatal)",
                          class_name, exc_info=True)
            if token is not None:
                wrap_tokens.append(token)
        reader = ConvInjectReader(capture, path=path, alive_path=alive_path,
                                  poll_interval_s=poll_interval_s)
        reader.start()
        log.info("conv-inject reader installed (capturing: %s)",
                 [t[1] for t in wrap_tokens] or "no handler classes")
        return (reader, wrap_tokens)
    except Exception:
        log.exception("inject-reader install failed (non-fatal)")
        return None


def remove_inject_reader(token) -> None:
    """Stop the reader and restore the wrapped handler classes.

    Safe with ``None``. Best-effort — failures are swallowed. Only a binding
    that still carries our capture tag is restored (never clobbers an
    unrelated re-patch by someone else).
    """
    if token is None:
        return
    try:
        reader, wrap_tokens = token
        try:
            reader.stop()
        except Exception:
            log.debug("inject-reader stop failed (non-fatal)", exc_info=True)
        for module, class_name, original in reversed(wrap_tokens):
            try:
                current = getattr(module, class_name, None)
                if getattr(current, _CAPTURE_TAG, False):
                    setattr(module, class_name, original)
            except Exception:
                log.debug("handler class restore failed for %s (non-fatal)",
                          class_name, exc_info=True)
        log.info("conv-inject reader removed (delivered=%d malformed=%d "
                 "errors=%d dropped=%d)", reader.delivered, reader.malformed,
                 reader.errors, reader.dropped)
    except Exception:
        log.debug("inject-reader removal failed (non-fatal)", exc_info=True)

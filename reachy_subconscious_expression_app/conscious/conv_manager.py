"""In-process driver for the stock conversation loop (M62).

The stock conversation app's ``run()`` builds its OWN ``MovementManager``
(commands motors), ``HeadWobbler`` (drives the head from speech amplitude) and
camera worker, then on teardown disconnects the robot. Running that as-is
beside our in-process subconscious would recreate the dual motor-owner
conflict that forced the systemd containment, and its shutdown would tear down
the connection the subconscious is still using.

``ConvManager`` runs that same ``run()`` — reusing all its handler / stream /
launch orchestration, which is the brittle part — but as a *guest* on our
connection:

  * ``MovementManager`` is swapped for :class:`ConvMovementBridge`, so conv
    expression calls become ``MotionDesire``s on the shared queue and the
    subconscious (the single motor owner) animates them.
  * ``HeadWobbler`` is swapped for a no-op — we own head motion.
  * args are forced headless, no-camera, no-gradio.
  * the robot is wrapped so conv's ``client.disconnect()`` /
    ``media.close()`` (called in run()'s finally) become no-ops — the app
    shell owns the connection lifecycle, not the conv guest.

The swaps are done by patching the two construction points on the conv modules
for the duration of ``run()`` and restoring them after, rather than
reimplementing run()'s body (which would rot against conv-app churn).
"""

from __future__ import annotations

import argparse
import importlib
import os
import logging
import threading
from contextlib import ExitStack, contextmanager

from ..core.queue import DesiresQueue
from ..audio.volume import VolumeController
from ..expression import animation_audio
from .conv_agent_tool import (
    install_agent_tool, remove_agent_tool,
    install_submit_agent_tool, remove_submit_agent_tool,
)
from .conv_audio_tool import install_audio_tool, remove_audio_tool
from .conv_camera_tool import install_camera_tool, remove_camera_tool
from .conv_guide_tool import install_guide_tool, remove_guide_tool
from .conv_mcp_tools import install_mcp_tools, remove_mcp_tools
from ..conversation import reply_audio_meter
from ..conversation.backend_selector import auto_pipecat_requested
from .conv_mic_pump import install_nonblocking_mic, remove_nonblocking_mic
from .conv_inject import (
    HANDLER_MODULE_CLASSES,
    install_inject_reader,
    remove_inject_reader,
)
from .conv_introspection_tool import (
    install_introspection_tool,
    remove_introspection_tool,
)
from .conv_prompt import install_prompt_filter, remove_prompt_filter
from .conv_silence_tool import install_silence_tool, remove_silence_tool
from .conv_rover_tool import install_rover_tools, remove_rover_tools
from .conv_sleep_tool import install_sleep_tool, remove_sleep_tool
from .conv_settings_tool import install_settings_tools, remove_settings_tools
from .conv_guard_tool import install_enter_guard_tool, remove_enter_guard_tool
from .conv_ping_tool import install_ping_tool, remove_ping_tool
from .conv_saas_upgrade_tool import (
    install_saas_upgrade_tool,
    remove_saas_upgrade_tool,
)
from .conv_tools import restore_motion_tools, strip_motion_tools
from .movement_bridge import ConvMovementBridge
from .transcript_tap import install_transcript_tap, remove_transcript_tap

log = logging.getLogger("conscious.conv")

# NOTE: NO module-level env mutation or stock import here.
# Per restructure, importing this module (e.g. in hook or tests) must not
# touch os.environ or reachy_mini_conversation_app. All sanitization and
# handler override happen inside the managed session when running conv.


def _get_hf_token() -> str | None:
    """Return HF_TOKEN from env, or fall back to ~/.cache/huggingface/token or huggingface_hub."""
    import os
    from pathlib import Path
    def _ok(val: str | None) -> str | None:
        t = (val or "").strip()
        if not t or t.startswith("sk-"):
            return None
        return t

    tok = _ok(os.getenv("HF_TOKEN"))
    if tok:
        return tok
    tok_file = Path.home() / ".cache" / "huggingface" / "token"
    if tok_file.is_file():
        try:
            tok = _ok(tok_file.read_text())
            if tok:
                return tok
        except Exception:
            pass
    try:
        from huggingface_hub import get_token
        tok = _ok(str(get_token() or ""))
        if tok:
            return tok
    except Exception:
        pass
    return None


def _llm_saas_desired() -> bool:
    """Issue #11: persisted provider-mode asked for network LLM (not onboard HF)."""
    try:
        from ..core.provider_mode import llm_saas_desired
        if llm_saas_desired():
            return True
    except Exception:
        pass
    import os
    return (os.environ.get("CONVERSATION_BACKEND") or "").lower().strip() in ("openai", "gemini", "local")


def _authorize_wake_realtime():
    """Issue #71: gate an OpenAI Realtime session for THIS conversation.

    Called once per ``ConvManager.run``, before the env is prepared. It
    returns a ``realtime_guard.Ticket`` when the cost guard allows it
    (enabled, armed, budget left, not sleep-locked or e-stopped, no other
    session, realtime key present) AND either the live wake-word's pipeline
    is ``openai`` or a local-chat handoff is pending. The arm is consumed
    and the session's seconds are reserved. Otherwise it returns ``None``,
    and the session uses the robot-wide (local) backend.
    """
    try:
        from ..wakewords import pipeline_map
        from ..conversation import realtime_guard as rg
        if auto_pipecat_requested():
            return None
        pipe = pipeline_map.current_pipeline()
        handoff = rg.handoff_pending()
        if pipe.conversation != pipeline_map.CONVERSATION_OPENAI and not handoff:
            return None
        from ..behaviours import estop_latch, sleep_lock
        try:
            locked = bool(sleep_lock.is_locked())
        except Exception:
            locked = True  # fail closed
        try:
            estopped = bool(estop_latch.is_latched())
        except Exception:
            estopped = True  # fail closed
        requested = (pipe.realtime_model
                     if pipe.conversation == pipeline_map.CONVERSATION_OPENAI
                     else None)
        d = rg.authorize(locked=locked, estopped=estopped,
                         requested_model=requested)
        rg.consume_handoff()  # one-shot, whether authorise succeeded or not
        if not d.ok:
            log.warning("wake pipeline asks for OpenAI Realtime but the cost guard "
                        "refused (%s); using the robot-wide backend", d.reason)
            return None
        return d.ticket
    except Exception:
        log.exception("realtime guard authorise failed; using robot-wide backend")
        return None


def _stock_openai_class(mod):
    """The GENUINE stock ``OpenaiRealtimeHandler``, even after a previous
    session rebound the module attribute to the local or HF handler."""
    import importlib
    saved = getattr(mod, "_reachy_stock_OpenaiRealtimeHandler", None)
    if saved is not None:
        return saved
    cur = getattr(mod, "OpenaiRealtimeHandler", None)
    if (cur is not None and getattr(cur, "__module__", "") == mod.__name__
            and not getattr(cur, "_guard_is_guarded", False)):
        mod._reachy_stock_OpenaiRealtimeHandler = cur
        return cur
    mod = importlib.reload(mod)
    cur = mod.OpenaiRealtimeHandler
    mod._reachy_stock_OpenaiRealtimeHandler = cur
    return cur


def remember_stock_openai_class(mod) -> None:
    """Record the genuine stock class before anything rebinds it. Best effort."""
    try:
        _stock_openai_class(mod)
    except Exception:
        log.debug("could not record stock OpenaiRealtimeHandler", exc_info=True)


def _realtime_end_callback(stop_event=None):
    """When the guard ends a session: stop this conv loop and ask the guardian
    to sleep (plain, no lock), which is the same verb ``go_to_sleep`` uses. The
    robot then never sits awake with a dead socket."""
    def _cb(reason: str) -> None:
        log.warning("realtime guard ended the session (%s); stopping chat + sleeping", reason)
        if stop_event is not None:
            try:
                stop_event.set()
            except Exception:
                pass
        try:
            from ..core import live_contracts
            live_contracts.write_guardian_request(live_contracts.VERB_SLEEP, arg="plain")
        except Exception:
            log.exception("realtime guard: sleep request failed")
    return _cb


def _realtime_abort_check(stop_event=None):
    def _chk():
        from ..behaviours import estop_latch, sleep_lock
        try:
            if estop_latch.is_latched():
                return "estop"
        except Exception:
            return "estop"
        try:
            if sleep_lock.is_locked():
                return "sleep_locked"
        except Exception:
            return "sleep_locked"
        if stop_event is not None and stop_event.is_set():
            return "stopped"
        return None
    return _chk


def _bind_guarded_openai_handler(stop_event=None):
    """Bind a cost-guarded subclass of the genuine stock handler into the stock
    module for this session. Returns the class (``None`` if stock is absent)."""
    import importlib
    from ..conversation import realtime_guard as rg
    from ..conversation.guarded_realtime import make_guarded_handler_class
    try:
        mod = importlib.import_module("reachy_mini_conversation_app.openai_realtime")
    except Exception:
        log.warning("stock openai_realtime not importable; realtime guard cannot bind")
        return None
    base = _stock_openai_class(mod)
    mod = importlib.import_module("reachy_mini_conversation_app.openai_realtime")
    cls = make_guarded_handler_class(base)
    cls._guard_end_callback = staticmethod(_realtime_end_callback(stop_event))
    cls._guard_abort_check = staticmethod(_realtime_abort_check(stop_event))
    mod.OpenaiRealtimeHandler = cls
    try:
        import reachy_mini_conversation_app.config as stock_config
        cfg = getattr(stock_config, "config", None)
        if cfg is not None:
            cfg.BACKEND_PROVIDER = "openai"
            cfg.MODEL_NAME = rg.MINI_MODEL
    except Exception:
        log.debug("stock config not importable for realtime bind", exc_info=True)
    log.warning("realtime guard: bound %s (model=%s)", cls.__name__, rg.MINI_MODEL)
    return cls


def _apply_wake_openai_realtime() -> bool:
    """Point THIS session at OpenAI Realtime, but only with a guard ticket.

    Issue #71: the pipeline alone is not enough. A ticket from
    ``_authorize_wake_realtime`` (enabled + armed + budget) must be active.
    The real key is NOT copied into the process env. The guarded handler
    reads ``REACHY_OPENAI_REALTIME_KEY`` itself, so the LAN ``OPENAI_API_KEY``
    and ``OPENAI_BASE_URL`` are left alone for every other client in the
    process.
    """
    try:
        from ..conversation import realtime_guard as rg
        t = rg.active_ticket()
        if t is None or t.released:
            return False
        os.environ["CONVERSATION_BACKEND"] = "openai"
        os.environ["BACKEND_PROVIDER"] = "openai"
        os.environ["MODEL_NAME"] = t.model
        _bind_guarded_openai_handler()
        log.info("wake pipeline: guarded OpenAI Realtime for this session (model=%s, %.0fs)",
                 t.model, t.limit_s)
        return True
    except Exception:
        log.exception("wake pipeline OpenAI override failed -- using robot-wide backend")
        return False


def prepare_hf_conv_environment() -> dict[str, str | None]:
    """Top-level prepare: sanitize OPENAI_* env, force HF_TOKEN/BACKEND/CONVERSATION_BACKEND,
    and bind our HuggingFaceRealtimeHandler into the stock openai_realtime module.

    Must be called *before* any stock conv app imports (_load_conv / stock main) so that
    the transplanted code path sees clean env and our HF handler. Returns snapshot for
    later restore. This is the narrow "before the code path" contract for AC1/AC2.

    Issue #11: when provider-mode has persisted LLM=saas (openai/gemini) we leave
    OPENAI_* in place and set CONVERSATION_BACKEND to that backend instead of
    forcing huggingface. Default/missing provider-mode is still the HF path.
    """
    import os
    # Capture pre-state for everything we will touch. Snapshot BEFORE any mutation
    # so that even if code after this point raises, caller can still restore from
    # a complete pre image. (AC3 guarantee on prepare exceptions.)
    snapshot: dict[str, str | None] = {}
    for k in list(os.environ.keys()):
        if k.startswith("OPENAI_"):
            snapshot[k] = os.environ.get(k)
    for k in ("BACKEND_PROVIDER", "HF_TOKEN", "CONVERSATION_BACKEND", "MODEL_NAME"):
        if k not in snapshot:
            snapshot[k] = os.environ.get(k)

    if auto_pipecat_requested():
        # The local handler owns Pipecat's handshake and failure policy. Use
        # the vendor app's OpenAI dispatch slot to install that handler.
        os.environ["CONVERSATION_BACKEND"] = "local"
        os.environ["BACKEND_PROVIDER"] = "openai"
        return snapshot

    # Per-wake-word pipeline (wakewords.pipeline_map): the summoned agent may
    # ask for OpenAI Realtime for this session. Takes precedence over the
    # robot-wide backend; the managed session restores the env afterwards.
    if _apply_wake_openai_realtime():
        return snapshot

    saas_backend = None
    try:
        from ..core.provider_mode import desired_llm_backend
        saas_backend = desired_llm_backend()
    except Exception:
        saas_backend = None
    active_backend = saas_backend if saas_backend in ("openai", "gemini", "local") else None
    if active_backend is None and (os.environ.get("CONVERSATION_BACKEND") or "").lower().strip() == "local":
        active_backend = "local"
    if active_backend in ("openai", "gemini", "local"):
        # Honor persisted SaaS/local LLM upgrade. Do not strip OPENAI_* — the
        # network/local backend needs them. LiteLLM catalog is not touched.
        os.environ["CONVERSATION_BACKEND"] = active_backend
        os.environ["BACKEND_PROVIDER"] = "openai" if active_backend == "local" else active_backend
        hf_tok = _get_hf_token()
        if hf_tok:
            os.environ["HF_TOKEN"] = hf_tok
            snapshot.setdefault("_hf_from_cache", hf_tok)
        else:
            snapshot.setdefault("HF_TOKEN", os.environ.get("HF_TOKEN"))
        log.info(
            "provider-mode llm=%s; CONVERSATION_BACKEND=%s (no HF force)",
            active_backend,
            active_backend,
        )
        return snapshot

    # Now mutate: remove polluting OPENAI_* (if openai envvars cause grief for
    # stock backend selection inside conv path, they are unset here before
    # any further stock imports or run body).
    for k in list(snapshot.keys()):
        if k.startswith("OPENAI_"):
            os.environ.pop(k, None)
    # Force HF path in env (stock refresh / _normalize / is_gemini will see this).
    # Also force CONVERSATION_BACKEND because our local backend_selector.py
    # (and get_handler_module_class) key off it for HF vs openai/gemini.
    os.environ["BACKEND_PROVIDER"] = "huggingface"
    os.environ["CONVERSATION_BACKEND"] = "huggingface"
    # Ensure HF_TOKEN is in env (even if service .env had only OPENAI polluting)
    hf_tok = _get_hf_token()
    if hf_tok:
        os.environ["HF_TOKEN"] = hf_tok
        snapshot.setdefault("_hf_from_cache", hf_tok)
    else:
        snapshot.setdefault("HF_TOKEN", os.environ.get("HF_TOKEN"))

    # Bind our HF handler class so stock's "from ...openai_realtime import OpenaiRealtimeHandler"
    # (done inside stock conv_run / main after its own imports) gets the HF version.
    try:
        import reachy_mini_conversation_app.openai_realtime as stock_oa
        if active_backend == "local":
            from reachy_subconscious_expression_app.conversation.local_pipeline import LocalPipelineHandler
            stock_oa.OpenaiRealtimeHandler = LocalPipelineHandler
        else:
            from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler
            stock_oa.OpenaiRealtimeHandler = HuggingFaceRealtimeHandler
            stock_oa._hf_prepared = True
    except Exception:
        # best effort; early/module forces also attempt
        pass

    return snapshot


def _restore_env_snapshot(snapshot: dict[str, str | None] | None) -> None:
    """Restore OPENAI_* and control keys from a prepare snapshot. Safe if None."""
    if not snapshot:
        return
    import os as _os
    for k, v in list(snapshot.items()):
        if k.startswith("_hf_"):
            continue
        if v is None:
            _os.environ.pop(k, None)
        else:
            _os.environ[k] = v


def _sanitize_env_for_hf_conv() -> dict[str, str | None]:
    """Backward shim delegating to prepare (for any internal callers during transition)."""
    return prepare_hf_conv_environment()


@contextmanager
def managed_hf_conv_session():
    """Context manager that sanitizes env for HF conv, yields the snapshot,
    and guarantees restore in finally. This is the single authoritative
    envelope for AC2/AC3 env mutation.

    Pre-captures relevant env state *before* calling prepare, so that any
    exception inside prepare itself (or pre-_load shims) still results in
    full restore on the way out (AC3). The prepare's returned snapshot is
    yielded for the explicit load-guard and tests, but restore always uses
    the pre-capture.
    """
    import os as _os
    # Full pre-capture before prepare (covers prepare-raise, early shims,
    # _load exceptions etc). OPENAI_* grief is removed only inside prepare.
    pre_snapshot: dict[str, str | None] = {}
    for k in list(_os.environ.keys()):
        if k.startswith("OPENAI_") or k in ("BACKEND_PROVIDER", "HF_TOKEN", "CONVERSATION_BACKEND", "MODEL_NAME"):
            pre_snapshot[k] = _os.environ.get(k)
    for k in ("BACKEND_PROVIDER", "HF_TOKEN", "CONVERSATION_BACKEND", "MODEL_NAME"):
        pre_snapshot.setdefault(k, None)

    snapshot = None
    try:
        snapshot = prepare_hf_conv_environment()
        yield snapshot
    finally:
        # Always restore the pre state captured before any mutation.
        _restore_env_snapshot(pre_snapshot)


class _NoopHeadWobbler:
    """Stand-in for conv's ``HeadWobbler`` — commands no motors.

    Conv builds ``HeadWobbler(set_speech_offsets=mm.set_speech_offsets)``,
    calls ``start()`` / ``stop()`` and hands it to the tool deps. We own head
    motion in the subconscious, so every call here is a no-op. Accepts
    arbitrary args and answers any attribute with a no-op callable so a
    conv-version bump to the wobbler surface cannot break us.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def __getattr__(self, name: str):
        def _noop(*a: object, **k: object) -> None:
            return None
        return _noop


class _SuppressedClient:
    """Delegates to the real client but neuters ``disconnect()``."""

    def __init__(self, client: object) -> None:
        self._client = client

    def disconnect(self) -> None:
        log.info("conv client.disconnect() suppressed — shared-owner mode")

    def __getattr__(self, name: str):
        return getattr(self._client, name)


def _time_samples(frame) -> int:
    """Samples per channel in an audio frame: (N,), (N, C) or (C, N).

    Channels are the short axis, so the time axis is the longer one.
    """
    shape = getattr(frame, "shape", None)
    if shape is None:
        return len(frame)
    if len(shape) <= 1:
        return int(shape[0]) if shape else 0
    return int(max(shape[0], shape[1]))


class _SuppressedMedia:
    """Delegates to the real media but neuters ``close()``."""

    def __init__(self, media: object) -> None:
        self._media = media
        self._out_rate: int | None = None

    def close(self) -> None:
        log.info("conv media.close() suppressed — shared-owner mode")

    def push_audio_sample(self, frame) -> None:
        """conv's play_loop speaker hop; counted per Pipecat reply."""
        self._media.push_audio_sample(frame)
        if self._out_rate is None:
            self._out_rate = int(self._media.get_output_audio_samplerate())
        reply_audio_meter.METER.written(_time_samples(frame), self._out_rate)

    @property
    def audio(self):
        """console ``clear_audio_queue`` flushes ``media.audio``; meter it (#221)."""
        audio = getattr(self._media, "audio")
        return None if audio is None else _MeteredAudio(audio)

    def __getattr__(self, name: str):
        return getattr(self._media, name)


class _MeteredAudio:
    """Counts ``clear_player`` flushes as reply-audio drops, delegates the rest."""

    def __init__(self, audio: object) -> None:
        self._audio = audio

    def clear_player(self, *a, **k):
        try:
            return self._audio.clear_player(*a, **k)
        finally:
            reply_audio_meter.METER.cleared("console_clear")

    def __getattr__(self, name: str):
        return getattr(self._audio, name)


class _SharedRobotProxy:
    """Wrap the shared ReachyMini so the conv guest cannot tear down the
    connection the subconscious is still using.

    Everything delegates to the real robot except ``client.disconnect()`` and
    ``media.close()`` — the two things conv calls in its ``run()`` finally
    block — which become no-ops. The underlying media object is the same one
    our ``MediaAudioSink`` pushes to, so audio stays single-owned.
    """

    def __init__(self, robot: object) -> None:
        self._robot = robot
        self._client = _SuppressedClient(robot.client)
        self._media = _SuppressedMedia(robot.media)

    @property
    def client(self):
        return self._client

    @property
    def media(self):
        return self._media

    def __getattr__(self, name: str):
        return getattr(self._robot, name)


class ConvManager:
    """Runs the stock conversation loop in-process, motor-free, sharing the
    single ReachyMini and desires queue with the subconscious.

    ``run()`` blocks until ``stop_event`` is set (or conv exits on its own).
    """

    def __init__(
        self,
        *,
        reachy: object,
        queue: DesiresQueue | None = None,
        stop_event: threading.Event | None = None,
        settings_app: object | None = None,
        instance_path: str | None = None,
    ) -> None:
        self.reachy = reachy
        self.queue = queue or DesiresQueue()
        self.stop_event = stop_event or threading.Event()
        self.settings_app = settings_app
        self.instance_path = instance_path
        # Captured when conv constructs its movement manager (our bridge), so
        # we can report how many gestures it bridged on teardown.
        self.bridge: ConvMovementBridge | None = None
        self._transcript_tap = None
        self._inject_reader_token = None
        self._tools_token = None
        self._prompt_token = None
        self._sleep_tool_token = None
        self._guard_tool_token = None
        self._ping_tool_token = None
        self._saas_upgrade_tool_token = None
        self._agent_tool_token = None
        self._submit_agent_tool_token = None
        self._camera_tool_token = None
        self._silence_tool_token = None
        self._introspection_tool_token = None
        self._guide_tool_token = None
        self._mcp_tools_token = None
        self._mic_pump_token = None

    def _args(self) -> argparse.Namespace:
        """A motor-free, headless conv args namespace (mirrors parse_args)."""
        return argparse.Namespace(
            head_tracker=None,
            no_camera=True,
            local_vision=False,
            gradio=False,
            debug=False,
            robot_name=None,
        )

    def _load_conv(self):
        """Return ``(conv_run, moves_module, head_wobbler_module)``.

        A seam so tests can drive ``run()`` without importing the whole conv
        app (gradio / fastrtc / …).
        """
        import reachy_mini_conversation_app.main as conv_main
        from reachy_mini_conversation_app import moves as conv_moves
        from reachy_mini_conversation_app.audio import head_wobbler as conv_hw
        return conv_main.run, conv_moves, conv_hw

    def _load_console(self):
        """Return conv's ``console`` module (home of ``LocalStream``).

        A seam so tests can supply a fake without importing the vendor stack.
        """
        from reachy_mini_conversation_app import console as conv_console
        return conv_console

    def _load_handler_modules(self):
        """Import the vendor realtime handler modules for inject capture (M20).

        Returns ``[(module, class_name), …]`` for ``install_inject_reader``.
        A seam so tests can supply fakes (or ``[]``) without importing the
        heavy vendor stack. In production conv's ``run()`` would import the
        selected handler module seconds later anyway; importing both up front
        just front-loads a cached import so the capture wrap is in place
        BEFORE conv's lazy ``from … import <HandlerClass>`` resolves.
        """
        loaded = []
        for mod_name, class_name in HANDLER_MODULE_CLASSES:
            try:
                loaded.append((importlib.import_module(mod_name), class_name))
            except Exception:
                log.debug("handler module %s not importable — inject capture "
                          "skipped for it", mod_name, exc_info=True)
        return loaded

    def run(self) -> None:
        """Blocking: drive the conv loop until ``stop_event`` is set."""
        # Compatibility shim for stock conv code / reachy_mini that import from
        # huggingface_hub.errors.LocalEntryNotFoundError (name moved in newer hf_hub).
        try:
            from huggingface_hub.errors import LocalEntryNotFoundError
        except ImportError:
            try:
                from huggingface_hub.utils import LocalEntryNotFoundError as _Local
                import huggingface_hub.errors as _hfe
                _hfe.LocalEntryNotFoundError = _Local
            except Exception:
                class LocalEntryNotFoundError(Exception):
                    pass
                import huggingface_hub.errors as _hfe
                _hfe.LocalEntryNotFoundError = LocalEntryNotFoundError

        # Issue #71: the cost guard decides ONCE per conversation whether this
        # session may open OpenAI Realtime (consumes the arm, reserves budget).
        rt_ticket = _authorize_wake_realtime()
        rt_saved = None
        if rt_ticket is not None:
            try:
                import reachy_mini_conversation_app.openai_realtime as _stock_oa_rt
                import reachy_mini_conversation_app.config as _stock_cfg_rt
                _c = getattr(_stock_cfg_rt, "config", None)
                rt_saved = (_stock_oa_rt, _stock_oa_rt.OpenaiRealtimeHandler, _c,
                            getattr(_c, "BACKEND_PROVIDER", None), getattr(_c, "MODEL_NAME", None))
            except Exception:
                rt_saved = None

        try:
            self._run_managed(rt_ticket)
        finally:
            if rt_ticket is not None:
                from ..conversation import realtime_guard as _rg
                _rg.release(rt_ticket)  # idempotent; the handler normally settled it
                if rt_saved is not None:
                    mod, cls, c, bp, mn = rt_saved
                    mod.OpenaiRealtimeHandler = cls
                    if c is not None:
                        c.BACKEND_PROVIDER, c.MODEL_NAME = bp, mn

    def _run_managed(self, rt_ticket=None) -> None:
        import os
        with managed_hf_conv_session() as openai_env_snapshot, ExitStack() as auto_restore:
            auto_pipecat = auto_pipecat_requested()
            if auto_pipecat:
                import reachy_mini_conversation_app.openai_realtime as stock_oa

                auto_restore.callback(
                    setattr, stock_oa, "OpenaiRealtimeHandler", stock_oa.OpenaiRealtimeHandler,
                )

            # Early config shims (additional reachy_mini config wiring for HF direct/ws etc).
            # Handler bind is already done by prepare; this is for the extra helpers.
            try:
                import reachy_mini_conversation_app.config as stock_config
                import os
                stock_config.HF_BACKEND = 'huggingface'
                if auto_pipecat:
                    auto_restore.callback(
                        setattr, stock_config, "BACKEND_PROVIDER", stock_config.BACKEND_PROVIDER,
                    )
                    stock_config.BACKEND_PROVIDER = "openai"
                    cfg = getattr(stock_config, "config", None)
                    if hasattr(cfg, "BACKEND_PROVIDER"):
                        auto_restore.callback(
                            setattr, cfg, "BACKEND_PROVIDER", cfg.BACKEND_PROVIDER,
                        )
                        cfg.BACKEND_PROVIDER = "openai"
                else:
                    stock_config.BACKEND_PROVIDER = "huggingface"
                # 0.6.2 stock HF: do not overwrite HF_LOCAL_CONNECTION_MODE (it is
                # the constant "local"). Keep get_hf_connection_selection compatible
                # with HFConnectionSelection.has_target + session_url.
                def _get_hf_direct_ws_url():
                    return os.getenv('HF_REALTIME_WS_URL')
                if not hasattr(stock_config, "get_hf_direct_ws_url"):
                    stock_config.get_hf_direct_ws_url = _get_hf_direct_ws_url
                def _parse_hf_realtime_url(url):
                    from urllib.parse import urlparse, parse_qs
                    p = urlparse(url)
                    scheme = p.scheme
                    netloc = p.netloc
                    base = f"{scheme}://{netloc}"
                    ws_scheme = 'wss' if scheme == 'https' else 'ws'
                    ws_base = f"{ws_scheme}://{netloc}"
                    return type('Parsed', (), {
                        'base_url': base,
                        'websocket_base_url': ws_base,
                        'connect_query': parse_qs(p.query),
                        'has_realtime_path': '/realtime' in (p.path or ''),
                        'host': p.hostname,
                        'port': p.port,
                    })()
                stock_sel = getattr(stock_config, "get_hf_connection_selection", None)
                stock_has_target = False
                if callable(stock_sel):
                    try:
                        stock_has_target = hasattr(stock_sel(), "has_target")
                    except Exception:
                        stock_has_target = False
                if not stock_has_target:
                    stock_config.parse_hf_realtime_url = _parse_hf_realtime_url
                    def _get_hf_connection_selection():
                        mode = os.getenv('HF_REALTIME_CONNECTION_MODE', 'deployed')
                        session_url = (
                            getattr(stock_config, 'HF_REALTIME_SESSION_PROXY_URL', None)
                            or getattr(getattr(stock_config, 'HF_DEFAULTS', None), 'session_url', None)
                        )
                        return type('Sel', (), {
                            'mode': mode,
                            'session_url': session_url,
                            'has_target': bool(session_url),
                            'direct_ws_url': os.getenv('HF_REALTIME_WS_URL'),
                        })()
                    stock_config.get_hf_connection_selection = _get_hf_connection_selection
                hf_tok = _get_hf_token()
                if hf_tok:
                    os.environ["HF_TOKEN"] = hf_tok
                if hasattr(stock_config, 'config') and stock_config.config is not None:
                    cfg = stock_config.config
                    tok = hf_tok or os.getenv('HF_TOKEN')
                    if tok:
                        cfg.HF_TOKEN = tok
                    for k, env_default in [('MODEL_NAME', 'my-org/private-Model-7B'), ('PROFILES_DIRECTORY', None), ('REACHY_MINI_CUSTOM_PROFILE', None)]:
                        if not getattr(cfg, k, None):
                            setattr(cfg, k, os.getenv(k) or env_default)
                if hf_tok:
                    stock_config.HF_TOKEN = hf_tok
            except Exception:
                log.debug("early HF backend force (non-fatal)", exc_info=True)

            # Defensive class re-bind (prepare already did it).
            # Issue #11: skip when provider-mode asked for network LLM.
            try:
                if not _llm_saas_desired():
                    import reachy_mini_conversation_app.openai_realtime as stock_oa
                    from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler
                    stock_oa.OpenaiRealtimeHandler = HuggingFaceRealtimeHandler
                    log.info("EARLY FORCED local HuggingFaceRealtimeHandler for realtime chat")
            except Exception:
                log.debug("early HF handler class force (non-fatal)", exc_info=True)

            # The stock conv app builds its realtime handler (main.py:153) in the
            # *main* thread, where ``asyncio.get_event_loop()`` lazily creates a
            # loop. We drive conv from a worker thread, where Python 3.12 raises
            # "no current event loop" instead — crashing the handler ctor before a
            # single word is exchanged. Give this thread its own loop up front; the
            # conv loop's own ``asyncio.run()`` (console.launch) supersedes it.
            import asyncio
            try:
                asyncio.get_event_loop()
            except RuntimeError:
                asyncio.set_event_loop(asyncio.new_event_loop())

            # Guard _load so that even if it raises (before seams try/finally), we
            # restore env from the prepare snapshot via explicit call. This + the
            # managed context finally guarantees restore (AC3). The test asserts the
            # guarded load-except path with explicit _restore.
            try:
                conv_run, conv_moves, conv_hw = self._load_conv()
            except Exception:
                _restore_env_snapshot(openai_env_snapshot)
                raise

            def _make_movement_manager(*args: object, **kwargs: object) -> ConvMovementBridge:
                self.bridge = ConvMovementBridge(queue=self.queue)
                return self.bridge

            orig_mm = conv_moves.MovementManager
            orig_hw = conv_hw.HeadWobbler
            conv_moves.MovementManager = _make_movement_manager  # type: ignore[assignment]
            conv_hw.HeadWobbler = _NoopHeadWobbler  # type: ignore[assignment]
            proxy = _SharedRobotProxy(self.reachy)

            # openai_env_snapshot captured by the early prepare_hf_conv_environment()
            # (before any stock imports). It is used in finally to restore the original
            # polluting values. (Re-clean happens immediately before conv_run below
            # to ensure clean state at the entry point even if stock body did .env load.)

            # Ensure speaker volume is unmuted and set to 100% when entering chat mode from wake-word
            try:
                animation_audio.set_playback_volume(100)
            except Exception:
                log.debug("failed to set 100% volume entering chat mode", exc_info=True)

            # Disable SFX by default when entering chat mode (Issue #16).
            sfx_was_on = bool(animation_audio.sound_enabled())
            if sfx_was_on:
                animation_audio.set_sound_enabled(False, mute_volume=False)

            # One try/finally covers all installs + the run so that a failure mid-
            # install still unwinds every handler that was already registered.
            try:
                # M78 — mirror conv's transcript into the chat-history file so the
                # subconscious ExpressionLLM can choose ambient motion from what's being
                # said. Installed for this conv session, removed in the finally.
                self._transcript_tap = install_transcript_tap()

                # The stock record loop pulls the mic (GStreamer try_pull_sample,
                # up to 20 ms) synchronously ON the conv asyncio loop, which starves
                # aiortc's UDP socket: the Pipecat server's ICE consent checks go
                # unanswered and it drops the call ~32 s in. Pull on a reader thread
                # for this session instead; restored in the finally.
                self._mic_pump_token = install_nonblocking_mic(self._load_console())

                # M20 — start the conv-inject inbox consumer for this session. The
                # completion handler (M34 agent inject-back) and the WebUI's
                # /simulate/text (M71) write JSONL lines into CONV_INJECT_FILE; this
                # reader tails the file from EOF, injects role:"system" lines as
                # passive context items and role:"user" lines as user turns that
                # trigger a model response, and stamps the conv-alive heartbeat the
                # writers' routing keys off. The handler-class wrap must be installed
                # BEFORE conv_run's lazy handler import resolves, hence here. Removed
                # in the finally (LIFO with the other seams); every failure inside the
                # reader is logged + swallowed so it can never disturb the conv loop.
                self._inject_reader_token = install_inject_reader(
                    self._load_handler_modules())

                # M79 — strip the conv model's body-motion tools (play_emotion / dance /
                # move_head / …). With M62 those calls were already rerouted motor-free
                # through ConvMovementBridge, but they flattened to a bland
                # acknowledge/calm; the subconscious's transcript-driven chooser (M78) is
                # now the sole source of conversational body language. Removed from both
                # the spec advertised to the realtime model and the dispatch registry,
                # for this session only; restored in the finally.
                self._tools_token = strip_motion_tools()

                # M81 — give the conv model a way to END the conversation. Sleep/wake is
                # the guardian's job, not the realtime model's, so without this the model
                # can't honour "goodbye, go to sleep" and the paid session runs until
                # something external sleeps it (which, folded, nothing does on its own).
                # We ADD one tool, go_to_sleep, whose handler writes the guardian's sleep
                # verb to the shared control channel — the same path the WebUI sleep
                # control uses. Installed after the strip so the LIFO restore in finally
                # (remove_sleep_tool before restore_motion_tools) unwinds cleanly.
                self._sleep_tool_token = install_sleep_tool()
                # Same seam as go_to_sleep: model can ask the guardian to
                # enter Guard (WebUI /guard/enter verb). Chat ends; patrol starts.
                self._guard_tool_token = install_enter_guard_tool()
                # Issue #71: voice arm for the OpenAI Realtime test (local chats
                # only, and only while the cost guard is enabled).
                self._rt_arm_tool_token = None
                if rt_ticket is None:
                    from .conv_realtime_tool import install_realtime_arm_tool
                    self._rt_arm_tool_token = install_realtime_arm_tool()

                # Proof tool: desk_ping must appear in the HF session tool list.
                self._ping_tool_token = install_ping_tool()

                # Issue #268 — rover tools: read-only status/battery/IMU, plus slow,
                # short moves that only work while a human has armed the motion gate.
                # Removal (in finally) stops the wheels and disarms the gate.
                self._rover_tool_token = install_rover_tools()

                # Issue #11 — onboard/SaaS provider_mode tool (upgrade/downgrade/status).
                self._saas_upgrade_tool_token = install_saas_upgrade_tool()

                # M83 — give the conv model a delegate_to_agent tool so it can hand a
                # self-contained task to the background agent (Hermes) and relay the
                # answer. The handler awaits the run to completion and RETURNS the
                # result as its tool output, which the realtime tool-call protocol feeds
                # back to the model — so the round-trip works without the (currently
                # dead in folded mode) async heartbeat/inject-file path. Installed after
                # the sleep tool so the LIFO restore in finally unwinds cleanly.
                self._agent_tool_token = install_agent_tool()
                # M84 — fire-and-forget variant: submit and return immediately;
                # guardian watcher delivers the result as a notification.
                self._submit_agent_tool_token = install_submit_agent_tool()

                # M88 — give the conv model a WORKING camera/"look" tool. The vendor
                # camera tool reads from deps.camera_worker, which is None when we run
                # conv folded/headless (no_camera=True), so it always answers "Camera
                # worker not available" — the model truthfully says it can't see. We
                # REPLACE conv's "camera" entry with one that grabs a frame from the
                # SHARED robot's media (proxy.media.get_frame() -> the one real source
                # the guardian owns) and returns {"b64_im": …}; we keep the name "camera"
                # so the realtime backend's input_image injection fires and the model
                # actually sees the frame. The conv "look" is kept off the guard camera
                # contract (privacy). Installed after the agent tool so the LIFO restore
                # in finally (remove_camera_tool before remove_agent_tool) unwinds
                # cleanly; the shared proxy is the same one handed to conv_run below.
                self._camera_tool_token = install_camera_tool(proxy)

                # silence tool — give the conv model a "go quiet" tool that mutes the
                # ALSA volume (volume.py / PCM mixer) WITHOUT ending the conversation.
                # Sleep (M81) is too blunt when the user just wants it to hush but keep
                # listening. The handler calls set_percent(0) on a SHARED VolumeController;
                # volume returns on the next genuine wake-word, where the guardian calls
                # restore_full(). This touches only the system mixer — no motors, no robot
                # connection. Installed after the camera tool so the LIFO restore in
                # finally unwinds cleanly; uses its own VolumeController (the guardian owns
                # a separate one for the sleep fade — both just shell out to the same
                # amixer PCM control, so there's no shared in-process state to coordinate).
                self._silence_tool_token = install_silence_tool(VolumeController())

                # audio_control tool (Issue #16) — volume & SFX toggle + query.
                self._audio_tool_token = install_audio_tool()

                # Issue #65 — voice self-configuration (rest/sleep times, noise
                # wake, wake-word listening, volume preference, report).
                self._settings_tools_token = install_settings_tools()

                # M60 — give the conv model READ-ONLY introspection over its own body.
                # Since M79 all body language comes from the subconscious in a separate
                # process, so the model can't answer "what was that dance?" / "how are
                # you feeling?" except by guessing. describe_current_expression reads
                # the already-published contracts (guardian state, motor_state, M66
                # recency, M27 mood, transcript categorisation feed — the same read-
                # side the Signals tab uses) and returns a compact snapshot the model
                # narrates. No motors, no writes. Installed after the silence tool so
                # the LIFO restore in finally (remove_introspection before
                # remove_silence) unwinds cleanly.
                self._introspection_tool_token = install_introspection_tool()

                # M43 — give the DEFAULT persona (Nabu, the concierge) a
                # query_user_guide tool so it can answer "what can you do?" / "how do I
                # turn on guard mode?" from the robot's real USER_GUIDE.md. The handler
                # searches the guide on-device with an in-memory BM25 index (the
                # entity_search Haystack pattern) and returns the best section(s) for
                # the model to relay in its own voice. The guide is read live from
                # REACHY_USER_GUIDE_PATH (default ~/reachy-boot/USER_GUIDE.md) and
                # degrades gracefully when absent (tool answers "unavailable"). Gated to
                # the default persona — themed personas aren't feature-guides — so
                # install is a no-op (returns None) under any other persona. Installed
                # after the introspection tool so the LIFO restore in finally
                # (remove_guide_tool before remove_introspection_tool) unwinds cleanly.
                self._guide_tool_token = install_guide_tool()

                # M97 — surface the ENABLED MCP bridges (Home Assistant and friends) to
                # the live realtime conversation, so the voice model can actuate the
                # home mid-conversation: read state AND call services (lights / climate /
                # locks). The user has explicitly authorised real write actuation by the
                # voice model. For each enabled registry bridge we open it (reusing the
                # llm_harness MCP plumbing) on a DEDICATED host thread+loop — entirely
                # off the conv loop so a slow HA call can't stall audio — list+filter its
                # tools (M29.3 whitelist), and add each as a namespaced conv tool
                # (home_assistant_get_states, …) to conv's two registry globals. Gated on
                # the default-ON master toggle (conv_mcp_settings); a bridge that fails to
                # launch is skipped with a WARN, never killing the conv. Installed LAST so
                # its teardown (heaviest — sessions + uvx subprocesses) unwinds FIRST in
                # the finally below (LIFO).
                self._mcp_tools_token = install_mcp_tools()

                # M80 — strip the now-stale movement/expression guidance from the conv
                # model's session prompt. M79 removed the body-motion tools, but the
                # vendor prompt still tells the model "the head can move" / "enable head
                # tracking", inviting it to narrate gestures it can no longer perform.
                # We wrap conv's get_session_instructions to drop those lines and append
                # an authoritative "your body is animated automatically; don't move or
                # narrate movement" clause. Restored in the finally.
                self._prompt_token = install_prompt_filter()

                # Re-apply to stock config (in case any refresh from load_dotenv inside run()
                # or prior state had polluted; sanitize/prepare was done early before _load).
                # We intentionally do NOT re-assign openai_env_snapshot here so the original
                # snapshot (with pre-call polluters) is used for restore in finally.
                try:
                    import reachy_mini_conversation_app.config as stock_config
                    import os as _os_for_tok
                    if not _llm_saas_desired():
                        stock_config.BACKEND_PROVIDER = "huggingface"
                        stock_config.HF_BACKEND = "huggingface"
                    hf_tok = _os_for_tok.environ.get("HF_TOKEN") or _get_hf_token()
                    if hf_tok:
                        stock_config.HF_TOKEN = hf_tok
                        if hasattr(stock_config, "config") and stock_config.config is not None:
                            stock_config.config.HF_TOKEN = hf_tok
                except Exception:
                    log.debug("pre-conv-run HF config re-force (non-fatal)", exc_info=True)

                # Force the realtime handler:
                # When backend is "local", bind LocalPipelineHandler.
                # When onboard HF, bind HuggingFaceRealtimeHandler.
                # When network SaaS (openai/gemini), skip HF force.
                backend = (os.environ.get("CONVERSATION_BACKEND") or "").lower().strip()
                if not backend:
                    try:
                        from ..core.provider_mode import desired_llm_backend
                        backend = (desired_llm_backend() or "").lower().strip()
                    except Exception:
                        backend = ""

                if backend == "local":
                    try:
                        import reachy_mini_conversation_app.openai_realtime as stock_oa
                        from reachy_subconscious_expression_app.conversation.local_pipeline import LocalPipelineHandler
                        stock_oa.OpenaiRealtimeHandler = LocalPipelineHandler
                        log.info("FORCED local LocalPipelineHandler for realtime chat (local pipeline mode)")
                    except Exception:
                        log.debug("late local realtime handler force (non-fatal)", exc_info=True)
                else:
                    forced = False
                    skip_hf_force = _llm_saas_desired()
                    try:
                        if not skip_hf_force:
                            import reachy_mini_conversation_app.openai_realtime as stock_oa
                            from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler
                            stock_oa.OpenaiRealtimeHandler = HuggingFaceRealtimeHandler
                            log.info("FORCED local HuggingFaceRealtimeHandler for realtime chat (active mode)")
                            forced = True
                    except Exception:
                        log.debug("late HF realtime handler force (non-fatal; early/module forces + sanitize already applied)", exc_info=True)

                    # Guarantee: if the module became importable, ensure our handler is the one bound
                    # (covers partial failure cases in harnesses).
                    if not forced and not skip_hf_force:
                        try:
                            import reachy_mini_conversation_app.openai_realtime as stock_oa2
                            from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler
                            if getattr(stock_oa2, "OpenaiRealtimeHandler", None) is not HuggingFaceRealtimeHandler:
                                stock_oa2.OpenaiRealtimeHandler = HuggingFaceRealtimeHandler
                        except Exception:
                            pass

                    # final guarantee immediately before the stock conv_run() call (fix for
                    # cases where early/late force excepted; ensures HF handler for the
                    # transplanted path per AC1).
                    if not skip_hf_force:
                        try:
                            import reachy_mini_conversation_app.openai_realtime as _final
                            from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler
                            if getattr(_final, "OpenaiRealtimeHandler", None) is not HuggingFaceRealtimeHandler:
                                _final.OpenaiRealtimeHandler = HuggingFaceRealtimeHandler
                        except Exception:
                            pass

                # Re-clean *immediately before* invoking the stock conv_run entry point
                # (counters any load_dotenv/refresh inside stock main.run). We do not
                # overwrite openai_env_snapshot; the one from the very first prepare is
                # used in finally to restore the caller's original polluting values.
                prepare_hf_conv_environment()
                if auto_pipecat_requested():
                    # Bind after prepare, before stock dispatch, so a stale
                    # vendor class/setting cannot launch another provider.
                    import reachy_mini_conversation_app.openai_realtime as stock_oa
                    from ..conversation.local_pipeline import LocalPipelineHandler

                    stock_oa.OpenaiRealtimeHandler = LocalPipelineHandler
                elif rt_ticket is not None:
                    # Last bind wins: the guarded handler gets THIS session's
                    # stop_event for its abort check + end callback.
                    _bind_guarded_openai_handler(self.stop_event)

                log.info("conv loop starting in-process (motor-free, shared connection)")
                conv_run(
                    self._args(),
                    robot=proxy,
                    app_stop_event=self.stop_event,
                    settings_app=self.settings_app,
                    instance_path=self.instance_path,
                )
            finally:
                # M97 — tear the MCP host down FIRST: it owns the heaviest, most
                # leak-prone resources (live stdio sessions + uvx subprocesses + a
                # background loop/thread), so we close them before anything else
                # unwinds — no zombie subprocess can outlive the conv session.
                remove_mcp_tools(getattr(self, "_mcp_tools_token", None))
                remove_prompt_filter(getattr(self, "_prompt_token", None))
                remove_guide_tool(getattr(self, "_guide_tool_token", None))
                remove_introspection_tool(
                    getattr(self, "_introspection_tool_token", None))
                remove_settings_tools(getattr(self, "_settings_tools_token", None))
                remove_audio_tool(getattr(self, "_audio_tool_token", None))
                remove_silence_tool(getattr(self, "_silence_tool_token", None))
                remove_camera_tool(getattr(self, "_camera_tool_token", None))
                remove_submit_agent_tool(getattr(self, "_submit_agent_tool_token", None))
                remove_agent_tool(getattr(self, "_agent_tool_token", None))
                remove_saas_upgrade_tool(getattr(self, "_saas_upgrade_tool_token", None))
                remove_rover_tools(getattr(self, "_rover_tool_token", None))
                remove_ping_tool(getattr(self, "_ping_tool_token", None))
                from .conv_realtime_tool import remove_realtime_arm_tool
                remove_realtime_arm_tool(getattr(self, "_rt_arm_tool_token", None))
                remove_enter_guard_tool(getattr(self, "_guard_tool_token", None))
                remove_sleep_tool(getattr(self, "_sleep_tool_token", None))
                restore_motion_tools(getattr(self, "_tools_token", None))
                remove_inject_reader(getattr(self, "_inject_reader_token", None))
                remove_transcript_tap(getattr(self, "_transcript_tap", None))
                remove_nonblocking_mic(self._mic_pump_token)
                self._mic_pump_token = None
                if sfx_was_on:
                    try:
                        animation_audio.set_sound_enabled(True, mute_volume=False)
                    except Exception:
                        log.exception("failed to restore animation sound in conv finally")
                conv_moves.MovementManager = orig_mm  # type: ignore[assignment]
                conv_hw.HeadWobbler = orig_hw  # type: ignore[assignment]

                # Env restore is done exclusively by the managed_hf_conv_session context manager.
                # (inner finally only does seam restores)

                counters = (
                    "n/a" if self.bridge is None
                    else f"bridged={self.bridge.bridged} dropped={self.bridge.dropped}"
                )
                log.info("conv loop exited (%s)", counters)

    # Backward-compatible / requirement alias
    _run_conv = run

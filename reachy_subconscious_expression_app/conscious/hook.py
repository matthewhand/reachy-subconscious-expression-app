"""In-process ConsciousHook (M62): run conversation in a thread, not systemd.

The guardian drives conversation through a :class:`ConsciousHook`: ``start()``
after wake, ``stop()`` on sleep, and ``is_active()`` to keep the inactivity
timer from auto-sleeping mid-chat (M76). ``SystemdConsciousHook`` implements
that by ``systemctl start/stop`` of the separate conv *service*.

``InProcessConsciousHook`` implements the same contract by spinning a
:class:`ConvManager` in a daemon thread that shares our ReachyMini + desires
queue — no second process, no second motor owner, no systemd containment.
"""

from __future__ import annotations

import logging
import threading
import time

from ..guardian.orchestrator import ConsciousHook
from ..core.queue import DesiresQueue
from .conv_manager import ConvManager, prepare_hf_conv_environment, _restore_env_snapshot

log = logging.getLogger("conscious.hook")

# How long the conv thread will wait for the head to reach the awake posture
# before engaging the realtime conversation anyway (a slow/broken subconscious
# must not wedge conversation forever). Env-overridable for tuning/tests.
import os as _os
_AWAKE_POSTURE_TIMEOUT_S = float(
    _os.environ.get("REACHY_CONV_AWAKE_POSTURE_TIMEOUT_S", "8.0"))
# Thread-alive is not session-alive. After a failed realtime startup the
# conv thread can sit in the retry loop forever; start() used to ignore
# that zombie so POST /wake conversation=true was a no-op. Grace covers
# the first handshake so a double-start during boot stays idempotent.
_SESSION_LIVE_S = 30.0
_START_GRACE_S = 45.0


class InProcessConsciousHook(ConsciousHook):
    """Start/stop the conversation loop in-process instead of via systemd."""

    def __init__(
        self,
        *,
        reachy: object,
        queue: DesiresQueue,
        settings_app: object | None = None,
        instance_path: str | None = None,
        join_timeout_s: float = 10.0,
    ) -> None:
        self._reachy = reachy
        self._queue = queue
        self._settings_app = settings_app
        self._instance_path = instance_path
        self._join_timeout_s = join_timeout_s
        self._lock = threading.Lock()
        self._manager: ConvManager | None = None
        self._thread: threading.Thread | None = None
        self._started_at: float = 0.0
        self._stop_seq = 0  # Cancel an in-flight restart if Guardian stops us.

        # Sanitize (unset OPENAI_* etc) then force HF handler class replacement
        # *before* the first stock import of openai_realtime in this process.
        # This ensures module-level backend selection inside stock sees only HF
        # (no openai envvar grief) when the transplanted conv path is used.
        # We restore immediately (single-use envelope) so the rest of the app
        # is unaffected until an actual conv session starts its managed context.
        try:
            snap = prepare_hf_conv_environment()
            try:
                import reachy_mini_conversation_app.openai_realtime as stock_oa
                # Issue #71: remember the genuine stock class before rebinding,
                # so the realtime cost guard can subclass it later.
                from .conv_manager import remember_stock_openai_class
                remember_stock_openai_class(stock_oa)
                if _os.environ.get("CONVERSATION_BACKEND") == "local":
                    try:
                        from ..conversation.local_pipeline import LocalPipelineHandler
                        stock_oa.OpenaiRealtimeHandler = LocalPipelineHandler
                        logging.getLogger("conscious.hook").info("HOOK-LEVEL FORCED LocalPipelineHandler (local backend mode)")
                    except Exception:
                        logging.getLogger("conscious.hook").debug("hook-level LocalPipelineHandler force failed", exc_info=True)
                else:
                    from ..conversation.huggingface_realtime import HuggingFaceRealtimeHandler
                    stock_oa.OpenaiRealtimeHandler = HuggingFaceRealtimeHandler
                    logging.getLogger("conscious.hook").info("HOOK-LEVEL FORCED (sanitized) HuggingFaceRealtimeHandler")
            finally:
                _restore_env_snapshot(snap)
        except Exception:
            logging.getLogger("conscious.hook").debug("hook-level HF force failed", exc_info=True)

    def _session_is_live(self) -> bool:
        """True iff the conv-alive heartbeat is fresh (a realtime session exists)."""
        try:
            from ..core.ephemeral_paths import path_for
            p = path_for("conv_alive")
            age = time.time() - p.stat().st_mtime
            return age <= _SESSION_LIVE_S
        except OSError:
            return False

    def start(self) -> None:
        restart_mgr = None
        restart_thread = None
        restart_stop_seq = None
        with self._lock:
            if (self._thread is not None and self._thread.is_alive()
                    and self._manager is not None
                    and self._manager.stop_event.is_set()):
                # A timed-out stop still owns a live thread. Never overlap sessions.
                log.error("conv previous stop is still pending; start refused")
                return
            if self._thread is not None and self._thread.is_alive():
                age = time.time() - (self._started_at or 0.0)
                if self._session_is_live() or age < _START_GRACE_S:
                    log.info("conv already running — start() ignored")
                    return
                log.warning(
                    "conv thread alive but session dead (age=%.0fs) — restarting",
                    age)
                restart_mgr, restart_thread = self._manager, self._thread
                restart_stop_seq = self._stop_seq
                # Keep both references visible throughout the join. Another
                # start cannot claim an empty slot while the old loop is alive.
                restart_mgr.stop_event.set()
        if restart_thread is not None:
            restart_thread.join(timeout=self._join_timeout_s)
            if restart_thread.is_alive():
                log.error("conv zombie did not stop; refusing overlapping restart")
                return
        with self._lock:
            if restart_stop_seq is not None:
                if self._stop_seq != restart_stop_seq:
                    log.info("conv restart cancelled by concurrent stop")
                    return
                if self._thread is restart_thread:
                    self._manager = None
                    self._thread = None
            if self._thread is not None and self._thread.is_alive():
                log.info("conv already running — start() ignored")
                return
            mgr = ConvManager(
                reachy=self._reachy,
                queue=self._queue,
                stop_event=threading.Event(),
                settings_app=self._settings_app,
                instance_path=self._instance_path,
            )
            t = threading.Thread(
                target=self._run_guarded, args=(mgr,),
                name="conv-loop", daemon=True,
            )
            self._manager = mgr
            self._thread = t
            self._started_at = time.time()
            t.start()
            log.info("conv loop thread started")

    def _run_guarded(self, mgr: ConvManager) -> None:
        while not mgr.stop_event.is_set():
            try:
                self._wait_for_awake_posture(mgr)
                if mgr.stop_event.is_set():
                    break
                mgr.run()
                if mgr.stop_event.is_set():
                    break
                # Vendor abort (session.update failed) often returns, not raises.
                # Retry so start() is not left owning a dead thread.
                log.warning("conv run() returned without stop — retry in 5s")
                mgr.stop_event.wait(5)
            except Exception:
                log.exception("conv loop crashed; will retry in 5s if not stopped")
                mgr.stop_event.wait(5)  # backoff before retry, to avoid tight loop on persistent error like 403
                # recreate a fresh manager for retry? but for simplicity, just loop; the stop will exit
                # Note: the outer thread will keep 'alive' so conscious reports as running


    def _wait_for_awake_posture(
        self, mgr: ConvManager, timeout_s: float | None = None
    ) -> None:
        """Hold the realtime conversation until the head has left the sleeping
        cradle and reached the AWAKE posture, so the robot never starts talking
        while its body is still docked.

        The subconscious energises the motors + plays ``wake_up()`` in its own
        thread and publishes ``motors_at_rest == False`` only AFTER that
        completes (subconscious/service.py energize path), so the motor-state
        flag is a faithful 'head is up' marker. Runs in THIS conv thread (not
        the guardian's wake() path), so wake() stays fast and the lifecycle
        state contract is unchanged.

        Bounded + best-effort: on timeout (a slow/broken subconscious) we log
        and proceed — conversation must not be wedgeable. Aborts immediately if
        the session is asked to stop during the wait."""
        from ..subconscious import motor_state

        budget = _AWAKE_POSTURE_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + budget
        while not mgr.stop_event.is_set() and time.monotonic() < deadline:
            try:
                # Issue #54: ignore a record left by another process/boot —
                # a stale motors_at_rest=False used to skip this wait while
                # the head was still docked.
                st = motor_state.read_state(same_process=True)
            except Exception:
                log.debug("awake-posture probe failed; proceeding", exc_info=True)
                return
            if isinstance(st, dict) and st.get("motors_at_rest") is False:
                return  # energised + wake_up() done → head is up
            mgr.stop_event.wait(0.1)
        if not mgr.stop_event.is_set():
            log.warning("conv start: awake posture not confirmed in %.0fs — "
                        "engaging conversation anyway", budget)

    def stop(self) -> None:
        with self._lock:
            mgr, t = self._manager, self._thread
            if mgr is not None:
                self._stop_seq += 1
                # Publish stopping before releasing the lock, so start()
                # cannot mistake this still-alive thread for a restart candidate.
                mgr.stop_event.set()
        if mgr is None:
            log.info("conv not running — stop() ignored")
            return
        if t is not None:
            t.join(timeout=self._join_timeout_s)
            if t.is_alive():
                log.error("conv loop did not exit within %.1fs; forcing Pipecat close",
                          self._join_timeout_s)
                try:
                    from ..conversation import pipecat_client
                    pipecat_client.force_close_from_guardian()
                except Exception:
                    log.exception("conv emergency Pipecat cleanup failed")
                # Bounded final chance for the conv thread to unwind naturally.
                t.join(timeout=min(0.5, max(0.1, self._join_timeout_s)))
                if t.is_alive():
                    log.error("conv still alive after emergency close; retaining ownership")
                    return
        with self._lock:
            if self._thread is t:
                self._manager = None
                self._thread = None
        log.info("conv loop stopped")

    def is_active(self) -> bool:
        """True iff the conv thread is alive — gates idle-sleep (M76)."""
        t = self._thread
        return t is not None and t.is_alive()

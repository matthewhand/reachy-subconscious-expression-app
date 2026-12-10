"""Folded app shell (M62): the single connection owner.

Standalone, the subconscious and the conversation app are two processes that
each open their own ReachyMini — the dual motor-owner conflict that nearly
toppled the robot and forced the systemd containment. This shell folds them
into ONE process with ONE connection:

  1. Gate on daemon readiness (M77), then open a single ``ReachyMini`` under
     the file ``motor_lock`` and hold both for the whole process lifetime — so
     this shell is the sole motor owner, and no stray standalone subconscious
     can grab the motors underneath it.
  2. Register a :class:`MediaAudioSink` so subconscious TTS shares the one
     audio device (``robot.media``) with the conversation loop.
  3. Run the :class:`Guardian` with that shared handle. The guardian spawns the
     subconscious (injected handle → no second lock/connection) and drives the
     conversation through an :class:`InProcessConsciousHook` — the conv loop in
     a thread, motor-free, on the same connection — instead of ``systemctl``.

On shutdown the guardian tears the subconscious down (which disables motors)
BEFORE the ``with`` closes the connection, so the robot is left at rest.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from .conscious.hook import InProcessConsciousHook
from .guardian.orchestrator import Guardian
from .core.motor_lock import MotorLockHeld, motor_lock
from .core.queue import DesiresQueue
from .subconscious.service import ensure_media_acquired, wait_for_daemon
from .tts.audio_sink import MediaAudioSink, reset_sink, set_sink

log = logging.getLogger("folded-app")


class FoldedApp:
    """Owns the single ReachyMini and wires guardian + in-process conv."""

    def __init__(
        self,
        *,
        instance_path: str | None = None,
        settings_app: object | None = None,
    ) -> None:
        self.instance_path = instance_path or os.environ.get(
            "REACHY_CONV_INSTANCE_PATH"
        )
        self.settings_app = settings_app
        self.queue = DesiresQueue()
        self._stop = threading.Event()
        self._guardian: Guardian | None = None

    def stop(self) -> None:
        """Stop the shell (breaks the pre-connection daemon wait and the
        guardian loop). Safe to call from a signal handler / any thread."""
        self._stop.set()
        g = self._guardian
        if g is not None:
            g.stop()

    def run(self) -> int:
        # M77: don't try to connect before the daemon SDK port is listening.
        wait_for_daemon(self._stop)
        if self._stop.is_set():
            log.info("stop requested before connect; exiting")
            return 0

        # M77.1: self-heal a `media_released` daemon BEFORE constructing
        # ReachyMini. A released daemon has no local camera socket, so the
        # constructor auto-selects the WEBRTC backend and ConnectionRefused-
        # crashes at construction — the 2026-06-05 crash-loop (4,324 restarts).
        # Best-effort and never blocks boot; runs right after the M77 readiness
        # gate so the daemon HTTP API is already listening.
        ensure_media_acquired()

        # #212: optional SDK ws no-compression shim (flag default off). Must
        # run before ReachyMini() opens its websocket; a bad flag raises.
        from .core import sdk_ws_options
        sdk_ws_options.install_from_env()

        # #216: optional Opus encoder child process for the Pipecat mic send
        # (flag default off). Started before the connection opens; a bad flag
        # or a child that fails to start raises.
        from .conversation import opus_proc
        opus_proc.install_from_env()

        from reachy_mini import ReachyMini

        log.info("folded app: opening the single ReachyMini (sole motor owner)")
        try:
            with motor_lock(name="folded-app"), ReachyMini() as reachy:
                return self._serve(reachy)
        except MotorLockHeld as e:
            log.error("folded app refusing to start — motor lock held: %s", e)
            return 3
        except Exception as e:
            log.exception("folded app crashed: %s", e)
            return 2

    def run_injected(self, reachy: object, *, lock_already_held: bool = False) -> int:
        """M63 — daemon-managed entry: serve on an ALREADY-OPEN connection.

        The Reachy Mini daemon's app framework (``ReachyMiniApp.wrapped_run``)
        opens the single ``ReachyMini`` itself and injects it into
        ``run(reachy_mini, stop_event)`` — under daemon management we must NOT
        construct our own (the daemon's ``RobotAppLock`` already made us the one
        managed motor owner, and a second connection would be exactly the dual-
        owner bug M62 killed). So this path:

          * never imports/constructs ``ReachyMini``,
          * skips ``wait_for_daemon`` (we were *launched by* the daemon) and the
            M77.1 media self-heal (the framework picked the media backend before
            connecting),
          * requires our file ``motor_lock`` — that is the cross-deploy-mode
            mutex: if the standalone systemd folded app is somehow live, we
            refuse (rc 3) instead of fighting it for the motors, and while we
            hold it no stray standalone process can start underneath us.
            The daemon entrypoint acquires it before opening the SDK handle.

        Lifetime of ``reachy`` is owned by the caller (the framework's ``with``
        block); we only borrow it for the duration of the guardian run.
        """
        if self._stop.is_set():
            log.info("stop requested before serve; exiting")
            return 0
        try:
            if lock_already_held:
                return self._serve(reachy)
            with motor_lock(name="daemon-app"):
                return self._serve(reachy)
        except MotorLockHeld as e:
            log.error("daemon-managed app refusing to start — motor lock "
                      "held (standalone deploy still live?): %s", e)
            return 3
        except Exception as e:
            log.exception("daemon-managed app crashed: %s", e)
            return 2

    def _serve(self, reachy: object) -> int:
        """Wire sink + hook + guardian onto ``reachy`` and block until stop.

        Shared by both connection-ownership modes: ``run()`` (standalone — we
        opened ``reachy`` ourselves) and ``run_injected()`` (M63 daemon-managed
        — the framework opened it). Must not open/close connections itself.
        """
        # Issue #205: owner-only Health snapshot socket (blocked in accept()).
        try:
            from .core import obs_status
            obs_status.start_server()
        except Exception:
            log.debug("obs status socket failed", exc_info=True)
        # Single persistent antenna-write gate (antenna-listening file).
        # Must wrap BEFORE guardian/subconscious take the handle.
        from .behaviours import antenna as antenna_mod
        antenna_mod.gate_reachy(reachy)

        # Subconscious TTS now shares the one audio device with conv.
        separate_voice = os.environ.get("REACHY_SEPARATE_VOICE") == "1"
        if separate_voice:
            from .guardian.voice_process import VoiceProcess
            hook = VoiceProcess()
            set_sink(hook)
        else:
            set_sink(MediaAudioSink(reachy))
            hook = InProcessConsciousHook(
                reachy=reachy,
                queue=self.queue,
                settings_app=self.settings_app,
                instance_path=self.instance_path,
            )
        self._guardian = Guardian(
            queue=self.queue, conscious=hook, reachy=reachy,
            # M62 — the conv loop runs continuously in-process, so the
            # wake-word lockout can't ride wake()/sleep() state edges; it
            # follows the conversation-activity heartbeat instead.
            manage_wake_for_conversation=True,
        )
        if separate_voice:
            from .behaviours import listening
            hook.wake_allowed = lambda: self._guardian._wake_word_allowed() and listening.enabled()
            self._guardian._listener_factory = hook.listener_factory
        log.info("folded app: handing shared connection to guardian")
        from .integrations import rover_wifi

        rover_stop = threading.Event()
        rover_thread = None
        try:
            # A stop() that raced guardian construction must still win: stop()
            # only forwards to the guardian it can see, so re-check the flag
            # now that self._guardian is assigned.
            if self._stop.is_set():
                self._guardian.stop()
            else:
                try:
                    rover_thread = rover_wifi.start(rover_stop)
                except Exception:
                    log.warning("rover Wi-Fi startup failed (non-fatal)", exc_info=True)
            return self._guardian.run()
        finally:
            rover_stop.set()
            if rover_thread is not None:
                try:
                    rover_thread.join(timeout=2.0)
                except Exception:
                    log.warning("rover Wi-Fi worker join failed (non-fatal)", exc_info=True)
            # Ensure the guardian (and via it the subconscious) is torn down even
            # if run() raised mid-startup — otherwise a startup exception AFTER
            # the subconscious spawned would skip _stop_subconscious() and leave
            # the motors ENERGISED (neither this finally nor ReachyMini.__exit__
            # de-energizes them). stop() is idempotent.
            g = getattr(self, "_guardian", None)
            if g is not None:
                try:
                    g.stop()
                except Exception:
                    log.warning("folded app: guardian.stop() during teardown "
                                "failed (non-fatal)", exc_info=True)
            # Revert to the default aplay sink so a subsequent
            # standalone run (or tests) isn't left pushing to a closed
            # media handle.
            if separate_voice:
                hook.close()
            reset_sink()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    app = FoldedApp()

    def _handler(signum, frame):
        log.info("got signal %s; stopping", signum)
        app.stop()

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)
    return app.run()


def _exit_quietly(rc) -> None:
    """Issue #61 — exit without racing daemon threads at finalisation.

    Daemon threads (wake-word listener, expression model, publishers) can still
    hold the stderr lock when the interpreter finalises, which aborts the
    process with "Fatal Python error: _enter_buffered_busy" on every guardian
    stop. The app has already torn down (motors, guardian) inside run(), so run
    the atexit handlers, flush logging and stdio, then ``os._exit``.
    ``REACHY_QUIET_EXIT=0`` restores a plain ``sys.exit``.
    """
    import atexit

    code = rc if isinstance(rc, int) else (0 if rc is None else 1)
    if (os.environ.get("REACHY_QUIET_EXIT") or "1").strip().lower() in ("0", "false", "no", "off"):
        sys.exit(rc)
    try:
        atexit._run_exitfuncs()
    except Exception:
        pass
    try:
        logging.shutdown()
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


if __name__ == "__main__":
    _exit_quietly(main())

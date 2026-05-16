"""Subconscious service main loop.

For M6 v1: a single thread that polls the desires queue every 100 ms,
drains anything new, and runs each through the motion executor. Owns the
ReachyMini handle exclusively.

Later milestones (M8) wrap this in the Guardian's lifecycle management so
the service can be started/stopped on wake/sleep without losing state.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from typing import Optional

from ..motor_lock import MotorLockHeld, motor_lock
from ..primitives import default_registry
from ..queue import DesiresQueue
from .motion_executor import execute_desire
from .motor_watchdog import MotorWatchdog
from .state_machine import State, StateMachine

log = logging.getLogger("subconscious")


class SubconsciousService:
    """One ReachyMini + one queue drain loop."""

    POLL_INTERVAL_S = 0.1

    def __init__(
        self,
        queue: DesiresQueue | None = None,
        state_machine: StateMachine | None = None,
        registry=None,
    ) -> None:
        self.queue = queue or DesiresQueue()
        self.state = state_machine or StateMachine(initial=State.IDLE)
        self.registry = registry or default_registry()
        self._stop = threading.Event()
        self._reachy = None  # set on start()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> int:
        from reachy_mini import ReachyMini

        log.info("subconscious starting")
        try:
            # M1.7: motor mutex. Refuse to start if another motor-owner is alive.
            with motor_lock(name="subconscious-body"), ReachyMini() as reachy:
                self._reachy = reachy
                reachy.enable_motors()
                reachy.wake_up()
                log.info("subconscious connected + motors energized")

                # M1.8: read-only watchdog observing motor positions.
                watchdog = MotorWatchdog(reachy)
                # Make the watchdog reachable by motion_executor through reachy
                # so it can ping precisely at play_move (not before).
                reachy._subconscious_watchdog = watchdog  # type: ignore[attr-defined]
                watchdog.start()
                try:
                    while not self._stop.is_set():
                        desires = self.queue.drain()
                        for d in desires:
                            if self._stop.is_set():
                                break
                            try:
                                execute_desire(d, reachy, self.registry)
                            except Exception:
                                log.exception("execute_desire raised; continuing")
                        self._stop.wait(self.POLL_INTERVAL_S)
                finally:
                    log.info("watchdog snapshot at shutdown: %s", watchdog.snapshot())
                    watchdog.stop()

                log.info("subconscious shutting down")
                try:
                    reachy.goto_sleep()
                except Exception:
                    log.exception("goto_sleep failed during shutdown")
                try:
                    reachy.disable_motors()
                except Exception:
                    log.exception("disable_motors failed during shutdown")

        except MotorLockHeld as e:
            log.error("subconscious refusing to start — motor lock held: %s", e)
            return 3
        except Exception as e:
            log.exception("subconscious crashed: %s", e)
            return 2
        log.info("subconscious stopped cleanly")
        return 0


def _install_sigterm_handler(svc: SubconsciousService) -> None:
    def _handler(signum, frame):
        log.info("got signal %s — stopping", signum)
        svc.stop()
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)

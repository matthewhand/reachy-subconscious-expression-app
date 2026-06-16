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

from ..guardian.orchestrator import ConsciousHook
from ..core.queue import DesiresQueue
from .conv_manager import ConvManager

log = logging.getLogger("conscious.hook")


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

    def start(self) -> None:
        with self._lock:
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
            t.start()
            log.info("conv loop thread started")

    def _run_guarded(self, mgr: ConvManager) -> None:
        try:
            mgr.run()
        except Exception:
            log.exception("conv loop crashed")

    def stop(self) -> None:
        with self._lock:
            mgr, t = self._manager, self._thread
            self._manager = None
            self._thread = None
        if mgr is None:
            log.info("conv not running — stop() ignored")
            return
        mgr.stop_event.set()
        if t is not None:
            t.join(timeout=self._join_timeout_s)
            if t.is_alive():
                log.warning("conv loop did not exit within %.0fs",
                            self._join_timeout_s)
        log.info("conv loop stopped")

    def is_active(self) -> bool:
        """True iff the conv thread is alive — gates idle-sleep (M76)."""
        t = self._thread
        return t is not None and t.is_alive()

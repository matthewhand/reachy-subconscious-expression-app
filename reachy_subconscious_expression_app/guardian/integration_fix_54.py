"""Import-time integration fixes for #54/#55/#56 overlap (Refs #54).

Applied from ``folded_app`` / ``guardian`` package import so we do not need to
push a 330 KB orchestrator rewrite through the MCP contents API.
"""
from __future__ import annotations

import logging

log = logging.getLogger("guardian.integration_fix_54")
_APPLIED = False


def apply() -> None:
    global _APPLIED
    if _APPLIED:
        return
    from . import orchestrator as orch
    from ..core import live_contracts

    Guardian = orch.Guardian

    # --- fix 1: urgent-notify estop gate (method vs getattr) ---------------
    _orig_urgent = Guardian._reconcile_urgent_notify_wake

    def _reconcile_urgent_notify_wake(self):
        # Bound method is always truthy — must CALL it.
        if self._estop_latched():
            return
        if getattr(self.state, "current", None) is None:
            return
        if self._sleep_locked():
            self._note_sleep_lock_block("urgent-notify", throttle_s=300.0)
            return
        from ..subconscious.state_machine import State
        if self.state.current != State.SLEEPING:
            return
        from ..notifications import peek_has_urgent
        if not peek_has_urgent():
            return
        orch.log.info(
            "urgent notification pending while SLEEPING — stand + max volume")
        self.wake(reason="urgent_notify", start_conversation=False)
        self._restore_volume_on_wake(force=True)

    Guardian._reconcile_urgent_notify_wake = _reconcile_urgent_notify_wake

    # --- fix 2: sleep-locked boot drops non-priority request verbs ---------
    _orig_run = Guardian.run

    def run(self):
        # Mirror the boot sleep-lock detection used inside the real run(),
        # then wrap discard_stale so a retain_priority filter follows it when
        # the lock holds. We patch discard once for this process.
        from ..behaviours import sleep_lock as _sl

        _orig_discard = live_contracts.discard_stale_guardian_requests

        def _discard_then_maybe_retain(max_age_s=10.0, path=None):
            dropped = _orig_discard(max_age_s, path=path)
            try:
                if _sl.is_locked():
                    more = live_contracts.retain_priority_guardian_requests(path=path)
                    if more:
                        orch.log.warning(
                            "sleep-locked boot: dropped %d non-priority "
                            "request(s) so they cannot clear the lock: %s",
                            len(more), more)
                        dropped = list(dropped) + list(more)
            except Exception:
                orch.log.debug(
                    "sleep-locked request filter failed (non-fatal)",
                    exc_info=True)
            return dropped

        live_contracts.discard_stale_guardian_requests = _discard_then_maybe_retain
        try:
            return _orig_run(self)
        finally:
            live_contracts.discard_stale_guardian_requests = _orig_discard

    Guardian.run = run
    _APPLIED = True
    log.info("guardian integration fixes #54/#55/#56 applied")

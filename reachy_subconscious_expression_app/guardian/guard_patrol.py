"""Guard patrol mode, motor-handoff barrier, and alert-cache mixin for Guardian."""

from __future__ import annotations

import json
import math
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable  # noqa: F401

from ..core.schema import MotionDesire
from ..subconscious.state_machine import State


def _orch():
    from . import orchestrator

    return orchestrator


class _GuardPatrolMixin:
    # ---- M86: guard-mode action-wakeword + patrol thread ----------------

    def _boot_into_guard(self) -> None:
        """Guard-on-boot worker: wait until the subconscious has connected +
        energized the motors, then enter guard mode. Spawned from run() only
        when the guard-on-boot flag is set. Bounded + best-effort.

        The wait matters: guard mode pauses the subconscious's motor writes
        (M86.2), so entering BEFORE the subconscious's initial energize would
        leave the patrol driving limp motors. We poll the motor-state contract
        for ``motors_at_rest == False`` (the subconscious flips it on connect).
        """
        from ..subconscious import motor_state

        deadline = _orch().time.monotonic() + 90.0
        while not self._stop.is_set() and _orch().time.monotonic() < deadline:
            st = motor_state.read_state(same_process=True)  # #54 staleness
            if st is not None and st.get("motors_at_rest") is False:
                break  # subconscious connected + motors energized
            self._stop.wait(1.5)
        if self._stop.is_set() or self._guard_mode_active:
            return  # shutting down, or a wake-word already started a patrol
        _orch().log.info("guard-on-boot: motors energized — entering guard mode")
        try:
            self._handle_guard_wake(_orch().GUARD_WAKE_MODEL)
        except Exception:
            _orch().log.exception("guard-on-boot: enter guard failed")

    def _boot_into_sleep(self) -> None:
        """Boot-mode 'sleep' worker: wait until the subconscious has energised
        the motors, then go to sleep so the robot powers on quietly and rests
        until a wake-word. Spawned from run() only when boot mode is 'sleep'.

        Mirrors :meth:`_boot_into_guard`: we wait for the subconscious to
        connect + energise (``motors_at_rest == False``) before sleeping, so the
        graceful ``sleep()`` teardown (stop subconscious, re-arm wake-word, fade
        volume) runs against a fully-up robot rather than racing the initial
        energise. Bounded + best-effort; a wake-word that arrives first wins
        (we bail if no longer the boot path)."""
        from ..subconscious import motor_state

        # Issue #59 — a rested boot (daemon motors disabled) never energises:
        # wait for the subconscious to publish its resting start instead, so
        # sleep()'s teardown sees rested_on_shutdown and never animates.
        want_rest = bool(self._boot_rested)
        deadline = _orch().time.monotonic() + (30.0 if want_rest else 90.0)
        while not self._stop.is_set() and _orch().time.monotonic() < deadline:
            st = motor_state.read_state(same_process=True)  # #54 staleness
            if st is not None and st.get("motors_at_rest") is want_rest:
                break  # subconscious connected (+ energised, unless rested)
            self._stop.wait(0.5 if want_rest else 1.5)
        # Bail if shutting down, already asleep, or a wake-word/guard already
        # moved us out of the plain boot-idle state.
        if self._stop.is_set() or self.state.current == State.SLEEPING:
            return
        if self._guard_mode_active:
            return  # a guard wake beat us to it — don't sleep out from under it
        _orch().log.info("boot mode sleep: motors %s — going to sleep",
                 "resting (rested boot)" if want_rest else "energized")
        try:
            self.sleep("boot")
        except Exception:
            _orch().log.exception("boot mode sleep: sleep failed")

    def _handle_guard_wake(self, model_name: str, *, force: bool = False) -> None:
        """M86 — the guard action-wakeword: TOGGLE the watchful patrol.

        Mirrors ``_handle_help_wake`` (runs under ``_lifecycle_lock``):

          * Mid-interaction (LISTENING/THINKING/SPEAKING/MUTED) → ignored for
            *voice* (force=False). The mic is disarmed during a conversation
            anyway (M59.7); belt-and-braces.
          * force=True (WebUI enter_guard): leave mid-interaction, stop the
            conversation, drop to IDLE, then ENTER. An explicit operator click
            must not be silently ignored — that left Guard "engaged" in the UI
            with no patrol / no camera frames.
          * From SLEEPING → wake just enough to watch: energise + go IDLE +
            spawn the subconscious (so TTS announces work). We do NOT call
            ``conscious.start()`` (no conversation) and do NOT switch persona.
          * Then TOGGLE guard mode: ENTER always stops conversation (via
            ``_enter_guard_mode``), announces "Entering guard mode…", publishes
            ``guard_mode_engaged=True`` and starts the patrol thread; EXIT
            announces "Leaving guard mode." and stops the patrol. Persona is
            left alone.
        """
        with self._lifecycle_lock:
            if self._motor_estop.is_set() and not self._guard_mode_active:
                # Issue #54 — patrol needs motors; entering under e-stop used
                # to spawn a fresh (unlatched) subconscious that energised.
                _orch().log.warning("guard enter refused: e-stop latched "
                            "(send enable_motors first)")
                return
            cur = self.state.current
            if cur in (State.LISTENING, State.THINKING, State.SPEAKING, State.MUTED):
                if not force:
                    _orch().log.info("guard wake ignored mid-interaction (state=%s)", cur.value)
                    return
                # Explicit operator request — leave mid-interaction for IDLE so
                # _enter_guard_mode can stop conv + engage cleanly.
                _orch().log.info(
                    "guard enter forced mid-interaction (state=%s) — "
                    "leaving chat for patrol",
                    cur.value,
                )
                if not self.state.transition(
                        State.IDLE, reason=f"guard:{model_name}"):
                    _orch().log.warning(
                        "guard enter: could not leave %s for IDLE — aborting",
                        cur.value)
                    return
            elif cur == State.SLEEPING and self._sleep_locked() and not force:
                self._note_sleep_lock_block(f"guard wake ({model_name})")
                return
            elif cur == State.SLEEPING:
                if force and self._clear_sleep_lock(f"enter_guard:{model_name}"):
                    _orch().log.info("guard enter (operator) cleared the sleep lock")
                _orch().log.info("guard wake from SLEEPING: waking to IDLE to watch (no conv)")
                if not self.state.transition(State.IDLE, reason=f"guard:{model_name}"):
                    return
                self._spawn_subconscious()
                # Restore volume: we woke from SLEEPING (the fade may have muted
                # us) and the guard enter/exit announces below are spoken — make
                # them audible. Best-effort; cancels any in-flight fade.
                self._restore_volume_on_wake()
                try:
                    self._enqueue_look_ahead()
                except Exception:
                    _orch().log.debug("guard look-ahead enqueue failed (non-fatal)",
                              exc_info=True)
            if not self._guard_mode_active:
                self._enter_guard_mode(model_name)
            else:
                self._exit_guard_mode(model_name)
        try:
            self.touch_activity()
        except Exception:
            _orch().log.exception("touch_activity failed in guard wake")

    def _enter_guard_mode(self, model_name: str) -> None:
        """Engage guard mode (caller holds ``_lifecycle_lock``).

        Announces (BASE/default voice — TTS-only, NO body primitive, so the
        announce doesn't fight the patrol thread for the motors), flips the
        ambient-suppression flag, publishes ``guard_mode_engaged=True`` and
        starts the patrol thread. Best-effort throughout: a publish/announce
        failure must not leave the flag half-set, so the flag flip + thread
        start come last and are the authoritative state.

        Always ends any live conversation first: Active → Guard must hang up
        chat so the patrol owns the robot (and the operator is not talking
        while the camera patrol runs).
        """
        _orch().log.info("ENTER guard mode (wake=%s)", model_name)
        self._cancel_look_at("guard")
        if self._look_at_busy:
            _orch().log.warning("Guard handoff deferred while look-at is still writing")
            return
        # Guard excludes Statue (the patrol owns camera + motors).
        self._drop_statue("guard")
        # Conversation is Active-only: hang up on every enter path (WebUI
        # Active→Guard, voice alexa, mid-interaction force). No-op when idle.
        self._stop_conversation(reason=f"enter_guard:{model_name}")
        # Pre-synth indoor alert lines (weapon / 2+ people / enter / exit)
        # if the phrase bank or system voice changed since boot. Hits the
        # same WAV cache the executor already plays; skip when current.
        try:
            self.ensure_guard_alert_cache()
        except Exception:
            _orch().log.debug("ENTER guard: alert-cache ensure failed (non-fatal)",
                      exc_info=True)
        # Wake-word is Sleep-only — drop the TFLite pool before patrol
        # vision (Haar/YOLO) can load.
        try:
            self._prepare_vision_budget()
        except Exception:
            _orch().log.debug("ENTER guard: vision budget failed (non-fatal)",
                      exc_info=True)
        # Announce with primitive (gesture) so switching *to* guard plays a
        # visible animation/ack (persona wake_emotion + speech). The desire is
        # processed while the subconscious still owns motors briefly; the
        # patrol's ENTER barrier waits for the busy event to clear before the
        # first pan, so the entry gesture finishes cleanly then the patrol
        # thread takes over as sole driver for sweeps.
        self._enqueue_announce_desire(
            "Entering guard mode. I'll keep watch.",
            reason="guard", with_primitive=True,
        )
        # Suppress the subconscious's own autonomous primitive motion while the
        # patrol thread owns the motors (see _guard_patrol_loop safety note).
        self._guard_suppress_ambient = True
        # Issue #54 — Statue may have rested the motors (torque off): bring
        # them up BEFORE the pause below, which blocks the subconscious's own
        # energise; otherwise the patrol pans limp motors.
        self._ensure_motors_energized("guard", timeout_s=6.0)
        # M86.2 — pause ALL subconscious motor WRITES (not just the antenna):
        # queued MotionDesires execute TTS-only and the wake-up/energize on a
        # respawn is skipped, so the patrol thread is the genuine sole driver.
        self._guard_motor_paused = True
        # Set the active flag BEFORE starting the patrol thread: the loop guards
        # on ``self._guard_mode_active``, so flipping it first avoids a race
        # where the freshly-started thread reads it as False and exits at once.
        self._guard_mode_active = True
        self._publish_guard_state(True)
        # M24/bug9 — the flags + the published engaged=True are committed before
        # the side effect that justifies them (the patrol thread). If
        # _start_guard_patrol fails (threading.Thread.start() can raise
        # RuntimeError under thread/resource exhaustion), guard would be left
        # "engaged but inert": motors paused (subconscious TTS-only), engaged=True
        # published, but NOTHING actually patrolling. Roll the flags back and
        # re-publish engaged=False so the state is consistent and a later guard
        # word / wake can cleanly re-enter.
        try:
            self._start_guard_patrol()
            self._record_mode(_orch().mode_history.guard_trigger(model_name))
        except Exception:
            _orch().log.exception("ENTER guard mode: patrol spawn failed — rolling back "
                          "guard flags (guard NOT engaged)")
            self._guard_suppress_ambient = False
            self._guard_motor_paused = False
            self._guard_mode_active = False
            self._publish_guard_state(False)

    def _exit_guard_mode(self, model_name: str) -> None:
        """Disengage guard mode (caller holds ``_lifecycle_lock``).

        Announces, stops + joins the patrol thread, clears the suppression flag
        and publishes ``guard_mode_engaged=False``. Does NOT touch persona or
        the conversation. Safe to call when already disengaged (the stop is
        idempotent).

        M24/bug3 — the EXIT race. ``_stop_guard_patrol`` joins with only a
        BOUNDED timeout; if the patrol thread is wedged inside a slow robot call
        it can still be ALIVE (and still able to issue one more motor command
        after that call returns) past the join. Unconditionally clearing
        ``_guard_motor_paused`` here would re-enable subconscious motor writes
        with the patrol still running => two concurrent owners on the one
        ReachyMini. So we only RESUME the subconscious (clear the pause +
        publish engaged=False) when the patrol is CONFIRMED stopped. If the join
        timed out we keep the subconscious motor-PAUSED (TTS-only, SAFE) and the
        stream gated open (the patrol is still publishing frames); the
        subconscious-supervisor reconcile clears the pause + restores body-yaw +
        publishes engaged=False once the thread truly dies."""
        _orch().log.info("EXIT guard mode (wake=%s)", model_name)
        # Announce (with gesture by default) + after we hand motors back,
        # an explicit wake-ack flick so switching *away* from guard always
        # produces a visible body animation (user expectation on tab click).
        self._enqueue_announce_desire(
            "Leaving guard mode.", reason="guard", with_primitive=True,
        )
        stopped = self._stop_guard_patrol()
        # Always exit guard mode itself: the active flag is what the reconcile
        # (and a fresh ENTER) key on. _guard_suppress_ambient is the weaker M86.1
        # gate; clearing it is harmless because while the patrol may still be
        # alive we KEEP the stronger _guard_motor_paused set below.
        self._guard_suppress_ambient = False
        self._guard_mode_active = False
        if stopped:
            # M86.2 — patrol confirmed stopped: resume subconscious motor writes.
            # The subconscious re-energises on its next non-paused desire (its
            # _wake_motors fires because motor_paused_fn now reads False).
            self._guard_motor_paused = False
            self._publish_guard_state(False)
            if model_name != "sleep":
                self._record_mode(_orch().mode_history.guard_trigger(model_name))
            # Visible ack so leaving guard via mode tab click plays animation.
            try:
                self._enqueue_wake_ack_flick()
            except Exception:
                _orch().log.debug("exit guard flick failed (non-fatal)", exc_info=True)
        else:
            # Wedged patrol: leave _guard_motor_paused TRUE so the subconscious
            # stays TTS-only (single owner preserved), and DO NOT publish
            # engaged=False yet — the patrol is still driving the camera, so the
            # live stream should stay up until the reconcile sees the thread die.
            _orch().log.warning("EXIT guard mode: patrol still alive past join — "
                        "subconscious stays motor-paused; reconcile pending")

    def _reconcile_guard_patrol_exit(self) -> None:
        """M24/bug3 — finish a deferred guard EXIT once the wedged patrol dies.

        When ``_exit_guard_mode`` could not confirm the patrol thread stopped
        within the bounded join it left the subconscious motor-PAUSED (TTS-only,
        SAFE) and the guard-engaged flag published True, deferring the cleanup to
        here. The subconscious-supervisor calls this each tick (under
        ``_lifecycle_lock``). The instant guard is no longer active AND the
        patrol thread has truly died AND the subconscious is still paused, we
        resume the subconscious (clear the pause), restore the SDK's automatic
        body-yaw the wedged thread never got to restore, null the thread ref, and
        publish engaged=False.

        Re-enter safe: a fresh ENTER sets ``_guard_mode_active`` True again, so
        the ``not self._guard_mode_active`` guard makes this a no-op then (the new
        patrol owns the motors and the subconscious must stay paused). Cheap +
        idempotent: a no-op on every normal tick (no wedged thread)."""
        with self._lifecycle_lock:
            if self._guard_mode_active:
                return
            t = self._guard_thread
            if t is None or t.is_alive():
                return  # no deferred-exit thread, or it's still wedged-alive
            if not self._guard_motor_paused:
                return  # already reconciled / normal exit already cleaned up
            _orch().log.info("guard EXIT reconcile: wedged patrol thread has died — "
                     "resuming subconscious + restoring body-yaw + publishing "
                     "guard disengaged")
            self._guard_thread = None
            if self._guard_yaw_restore_pending:
                self._set_automatic_body_yaw(self._reachy, True)
                self._guard_yaw_restore_pending = False
            self._guard_motor_paused = False
            self._publish_guard_state(False)
            self._record_mode("guard")

    def _publish_guard_state(self, engaged: bool) -> None:
        """Publish the guardian state carrying ``guard_mode_engaged`` (M86).

        Best-effort (write_guardian_state is itself no-raise): a publish
        failure must never break the toggle. Reuses the live state + armed flag
        so the WebUI's existing reader sees a consistent payload. Disengaging
        also CLEARS the lock-on (no lock-on is possible with guard off) so a
        stale "locked on" badge can't outlive guard mode."""
        if not engaged:
            self._guard_locked_on = False
            self._guard_tracked_label = None
            self._guard_body_yaw = None
            self._guard_yaw_extent = None
        try:
            _orch().live_contracts.write_guardian_state(
                self.state.current.value,
                wake_word_armed=self._wake_word_armed(),
                guard_mode_engaged=engaged,
                guard_locked_on=self._guard_locked_on,
                guard_tracked_label=self._guard_tracked_label,
                guard_body_yaw=self._guard_body_yaw,
                guard_yaw_extent=self._guard_yaw_extent,
                wake_origin=self._wake_origin,
                person_absent_s=self.person_absent_s(),
                statue=bool(getattr(self, "_statue", False)),
                preserve_guard=False,
            )
        except Exception:
            _orch().log.debug("publish guard state failed (non-fatal)", exc_info=True)

    def _publish_guard_lockon(self, controller) -> None:
        """Publish the patrol's live lock-on + position after a ``step()``.

        Called after every ``controller.step()``: when the controller's tracking
        state (``tracking`` / ``tracked_label``) OR its commanded position
        (``current_yaw`` / ``yaw_extent``) differs from what we last published,
        refresh the cached fields and re-publish so the WebUI lock-on badge and
        angle slider follow the patrol in near real time. A no-op when nothing
        changed, so a steady-state step costs only a few attribute reads.
        Best-effort + fully guarded — a publish hiccup must never disturb the
        patrol loop (the SOLE motor driver while engaged)."""
        try:
            locked = bool(getattr(controller, "tracking", False))
            label = controller.tracked_label if locked else None
            yaw = getattr(controller, "current_yaw", None)
            extent = getattr(controller, "yaw_extent", None)
            if locked == self._guard_locked_on \
                    and label == self._guard_tracked_label \
                    and yaw == self._guard_body_yaw \
                    and extent == self._guard_yaw_extent:
                return
            self._guard_locked_on = locked
            self._guard_tracked_label = label
            self._guard_body_yaw = yaw
            self._guard_yaw_extent = extent
            self._publish_state()
        except Exception:
            _orch().log.debug("publish guard lock-on failed (non-fatal)", exc_info=True)

    def _start_guard_patrol(self) -> None:
        """Spawn the daemon patrol thread (caller holds ``_lifecycle_lock``).

        Clears the stop Event FIRST, *before* the alive-check. Wave-2 QA
        (2026-06-05) found that a fresh ENTER landing while a prior DEFERRED-exit
        patrol thread is still wedged-alive would early-return on is_alive()
        WITHOUT clearing the stop, so when that thread finally unwedged its loop
        guard (``not _guard_stop.is_set()``) was still True and it EXITED —
        leaving guard published engaged but with NO motor owner and the
        subconscious frozen motor-paused (engaged-but-inert; the exact failure
        bug9 prevents, via a path bug9 didn't cover). Clearing the stop first
        RE-ADOPTS the wedged thread: it keeps patrolling under the re-entered
        session instead of exiting, and we still never spawn a second owner."""
        # Re-adopt a still-alive (wedged) thread rather than let it exit on a
        # stale stop: clear BEFORE the alive-check.
        self._guard_stop.clear()
        if self._guard_thread is not None and self._guard_thread.is_alive():
            _orch().log.warning("_start_guard_patrol: patrol already running — re-adopted "
                        "the live thread (stop cleared so it keeps patrolling)")
            return
        self._guard_thread = _orch().threading.Thread(
            target=self._guard_patrol_loop, name="guardian-guard-patrol",
            daemon=True,
        )
        self._guard_thread.start()
        _orch().log.info("guard patrol thread spawned")

    def _stop_guard_patrol(self) -> bool:
        """Signal the patrol thread to stop and join it (caller holds the lock).

        Idempotent + best-effort: tolerates no thread / an already-dead thread.
        The join is bounded so a wedged robot call can't hang the toggle.

        M24/bug3 — RETURNS whether the patrol thread is confirmed STOPPED (True)
        or is still alive past the bounded join (False). The caller
        (_exit_guard_mode) MUST keep the subconscious motor-paused while the
        patrol may still be commanding motors, so it needs to know whether the
        join actually succeeded. When the join times out we DELIBERATELY keep the
        live ``self._guard_thread`` reference (we do NOT null it) so the
        subconscious-supervisor reconcile can poll its ``is_alive()`` and clear
        the pause + restore body-yaw once it truly dies; nulling it here would
        strand the wedged thread invisibly and re-enable two motor owners."""
        self._guard_stop.set()
        t = self._guard_thread
        if t is not None and t.is_alive():
            _orch().log.info("stopping guard patrol thread...")
            t.join(timeout=_orch().DEFAULT_T_SHUTDOWN_S)
            if t.is_alive():
                _orch().log.warning("guard patrol thread did not exit within %ds — "
                            "keeping subconscious motor-paused until it dies "
                            "(reconcile will clear)", _orch().DEFAULT_T_SHUTDOWN_S)
                # Keep the reference for the reconcile; do NOT null it.
                return False
        self._guard_thread = None
        return True

    def _set_automatic_body_yaw(self, reachy, enabled: bool) -> None:
        """M86.3 — toggle the SDK's automatic body-yaw derivation (best-effort).

        The guard patrol needs MANUAL control of the base to pan left/right: the
        SDK builds ReachyMini with ``automatic_body_yaw=True`` (its default), so
        the daemon derives ``body_yaw`` from the head pose and overrides the
        manual ``body_yaw`` the patrol commands via ``goto_target`` — leaving the
        base ~centered. We call ``reachy.set_automatic_body_yaw(False)`` on patrol
        ENTER to hand the base to the patrol, and ``True`` on EXIT to restore the
        normal conversation/expression behaviour that relies on it.

        Best-effort by design: a None handle (tests / bench), a vendored SDK
        without the method, or any error is swallowed + logged so toggling it can
        never crash the patrol thread or wedge a later wake. On failure to
        DISABLE, the patrol simply degrades to the pre-fix head-only sweep; the
        RESTORE call in the loop's ``finally`` still runs regardless.
        """
        if reachy is None:
            return
        fn = getattr(reachy, "set_automatic_body_yaw", None)
        if not callable(fn):
            _orch().log.debug("set_automatic_body_yaw unavailable on reachy handle "
                      "(enabled=%s) — skipping", enabled)
            return
        try:
            fn(enabled)
            _orch().log.info("guard: set automatic_body_yaw=%s", enabled)
        except Exception:
            _orch().log.warning("guard: set_automatic_body_yaw(%s) failed (non-fatal)",
                        enabled, exc_info=True)

    def _wait_subconscious_motor_idle(self, timeout_s: float) -> bool:
        """M24/bug1 — bound-wait until the subconscious is NOT mid motor-write.

        The ENTER-race barrier: returns once ``_subconscious_motor_busy`` is
        clear (the subconscious is between motor writes), or after ``timeout_s``
        if a write is wedged. Returns True if it observed idle, False if it
        timed out or the owner could not be checked. The
        subconscious is already motor-PAUSED by the time this runs (set in
        _enter_guard_mode), so only the single already-in-flight write can keep
        the flag set; once it ends the flag stays clear."""
        try:
            ev = self._subconscious_motor_busy
            if not ev.is_set():
                return True
            _orch().log.info("guard ENTER: subconscious mid motor-write — waiting up to "
                     "%.1fs before the patrol's first motor command", timeout_s)
            # Event.wait(timeout) returns True when the event is SET; we want to
            # block while it is set, so loop until it is CLEAR or we time out.
            deadline = _orch().time.monotonic() + max(0.0, timeout_s)
            while ev.is_set():
                remaining = deadline - _orch().time.monotonic()
                if remaining <= 0:
                    _orch().log.warning("guard ENTER: subconscious still mid motor-write "
                                "after %.1fs — motor handoff deferred",
                                timeout_s)
                    return False
                # Short poll so we wake promptly when the flag clears; the busy
                # window is seconds, this poll cost is negligible.
                _orch().time.sleep(min(0.05, remaining))
            _orch().log.info("guard ENTER: subconscious motor-idle — patrol proceeding")
            return True
        except Exception:
            _orch().log.warning("motor handoff could not verify the active writer", exc_info=True)
            return False

    # Coarse up/down pitch (degrees) for the sweep's string head hints. Small —
    # the body yaw does the real looking; this is just a watchful nod cue.
    _HEAD_HINT_PITCH_DEG = {"up": 6.0, "down": -6.0, "level": 0.0}

    def _guard_head_pose(self, pitch_deg: float = 0.0, yaw_deg: float = 0.0):
        """Create a head pose with optional pitch (nod) and yaw (left/right twist).

        Used both for the sweep's pitch hints and for the patrol head-yaw animation
        sequence (pan base, head full one way, head full back, ...).
        """
        try:
            from reachy_mini.utils import create_head_pose  # type: ignore
            return create_head_pose(
                pitch=float(pitch_deg), yaw=float(yaw_deg), degrees=True
            )
        except Exception:
            _orch().log.debug("guard head pose derive failed; body-yaw only",
                      exc_info=True)
            return None

    def _guard_head_pose_for_hint(self, head_hint):
        """Translate a sweep head-hint into a 4x4 head pose.

        A NUMERIC hint is an EXPLICIT absolute pitch in degrees (the WebUI
        head-pitch slider). A STRING hint ("up"/"down"/"level") maps to a small
        coarse pitch. BOTH are built with ``create_head_pose`` (a real, importable
        SDK helper). The previous path derived from ``reachy_mini.INIT_HEAD_POSE``,
        but that constant is NOT in the installed SDK build — the import raised on
        EVERY pan, so this always returned None and guard pans logged ``head=none``
        (the head never moved). Routing through ``create_head_pose`` fixes that.
        Best-effort: returns None only if ``create_head_pose`` itself is
        unavailable, in which case the caller pans on body yaw alone. Never raises
        into the patrol loop."""
        if isinstance(head_hint, (int, float)) and not isinstance(head_hint, bool):
            return self._guard_head_pose(pitch_deg=float(head_hint))
        deg = self._HEAD_HINT_PITCH_DEG.get(head_hint or "level", 0.0)
        return self._guard_head_pose(pitch_deg=deg)

    def _guard_head_pose_up(self, pitch_deg: float):
        """A neutral head pose pitched UP by ``pitch_deg`` degrees (0 = level) —
        the stand-up-straight head pose.

        Built with the SDK's ``create_head_pose`` (a real, importable helper;
        pitch 0 returns the identity/neutral pose). Returns None only if the SDK
        helper isn't importable, in which case the caller pans on body yaw alone.
        Never raises into the patrol loop."""
        return self._guard_head_pose(pitch_deg=pitch_deg)

    def _guard_patrol_loop(self) -> None:
        """Daemon patrol loop — the SOLE motor driver while guard is engaged.

        Builds a :class:`PatrolController` whose injected callables bind to the
        SHARED reachy handle (``self._reachy``) and drives it one ``step()`` at
        a time, sleeping the controller's exponential backoff ``delay`` between
        steps. Loops while guard is engaged and ``_guard_stop`` is not set.

        SAFETY:
          * This thread is the patrol's motor driver, but the subconscious
            thread is ALSO alive and owns the same shared handle. M86.2 makes
            this thread the GENUINE sole driver: on enter we set
            ``self._guard_motor_paused`` (injected into the subconscious as
            ``motor_paused_fn``), which gates EVERY subconscious motor WRITE —
            queued MotionDesires execute TTS-only (announces still SPEAK, no
            primitive), the antenna-idle + micro-expression stand down, the
            wake-up/energize on a (re)spawn is skipped, and the auto-sleep
            goto_sleep/disable is deferred. ``_guard_suppress_ambient`` (M86.1)
            still independently gates the antenna for back-compat. The guard
            announce desires we enqueue carry NO primitive (TTS-only) and speak
            regardless. The flag is read LIVE, so a subconscious respawned by
            the M77 supervisor mid-patrol comes up paused too.
          * The M86.2 fix closed the live-observed race (two concurrent motor
            writers -> "Motor communication error!" -> subconscious killed).
            The motor_watchdog only READS positions (never commands motion), so
            it does not fight the patrol; it observes the patrol's own moves as
            real movement and the subconscious no longer commands play_move
            while paused, so it raises no spurious silent-fail either.
          * Every robot call is wrapped in try/except + logging; this thread
            MUST NEVER crash the guardian.
        """
        from ..guard.patrol import (
            DEFAULT_ALERT_EMOTIONS,
            PatrolController,
            build_sweep_plan,
        )

        reachy = self._reachy
        _orch().log.info("guard patrol loop started (reachy=%s)",
                 "shared" if reachy is not None else "none")
        # Acquire the handoff before the upright move, yaw-mode change, or
        # any setup whose finally block can issue motor commands.
        while self._guard_mode_active and not self._stop.is_set() and not self._guard_stop.is_set():
            if (not self._look_at_busy and not self._motor_estop.is_set()
                    and self._wait_subconscious_motor_idle(_orch()._guard_enter_motor_wait_s())):
                if (self._guard_mode_active and not self._guard_stop.is_set()
                        and not self._stop.is_set() and not self._motor_estop.is_set()):
                    break
            if self._guard_stop.wait(0.1):
                return
        else:
            return
        # Leave Sleep (or any dipped pose) standing upright, looking ahead,
        # before the first sweep. Best-effort; never wedge the patrol.
        if reachy is not None:
            try:
                from ..subconscious.service import _look_ahead_upright
                _look_ahead_upright(reachy)
            except Exception:
                _orch().log.debug("patrol look-ahead failed (non-fatal)", exc_info=True)

        # M86.3 — automatic body yaw is DISABLED for the duration of the patrol.
        # The SDK constructs ReachyMini with automatic_body_yaw=True (its
        # default), so the daemon AUTO-DERIVES body_yaw from the head pose and
        # OVERRIDES the manual body_yaw the patrol commands via goto_target ->
        # the base never pans (live: body_yaw stuck ~+0.08). Turning it off
        # hands manual control of the base to the patrol so left/right pan
        # actually moves. Best-effort: a missing method / SDK hiccup must never
        # crash the patrol — it just degrades to the pre-fix "head-only" sweep.
        # M24/bug8 — the disable call itself is now made INSIDE the try below so
        # the finally's RESTORE always pairs with it: previously the disable (and
        # the _guard_cadence() env read) sat OUTSIDE the try, so a malformed
        # REACHY_GUARD_* value raised in _guard_cadence() AFTER the disable and
        # the finally never ran, leaving auto body yaw OFF forever.
        detector = _orch()._get_guard_detector()

        # M86 gallery — persist every captured frame (+ look-position +
        # detections) to the tmpfs guard-session gallery so the WebUI can scrub
        # back through what the robot saw (the live /guard/stream only holds the
        # single latest frame). Best-effort: a gallery failure must NEVER
        # disturb the patrol, so construction is guarded and the closures below
        # null-check it. ``_gpos`` carries the last commanded look position into
        # ``_capture_frame``; ``_glast`` carries the saved entry id into
        # ``_detect`` so the right sidecar receives the detections (capture and
        # detect are separate phases of one patrol step).
        try:
            from ..guard.gallery import GuardGallery
            gallery = GuardGallery()
            gallery.new_session(_orch().time.time())
            _orch().log.info("guard gallery session opened at %s", gallery.root)
        except Exception:
            _orch().log.debug("guard gallery init failed (non-fatal)", exc_info=True)
            gallery = None
        # Dual-antenna expression (guard-only): left = mic level, right = person CV.
        # Applied on THIS patrol thread (sole motor owner while engaged).
        try:
            from ..guard.antennas import GuardAntennaController
            _guard_ants = GuardAntennaController()
            # Park at half mast immediately (natural patrol rest).
            if reachy is not None:
                try:
                    _guard_ants.apply(reachy)
                except Exception:
                    pass
        except Exception:
            _orch().log.debug("guard antennas init failed (non-fatal)", exc_info=True)
            _guard_ants = None
        _gpos = {"body_yaw": None, "head_hint": None}
        # Base-yaw correction gain applied to every body_yaw command. Initial
        # value is the sign-only invert default (REACHY_GUARD_BODY_YAW_INVERT);
        # the camera self-calibration below REPLACES it with a measured
        # sign+magnitude gain when it gets a confident reading. 1.0 = no change.
        _ycal = {"gain": (-1.0 if _orch()._guard_body_yaw_inverted() else 1.0)}
        # M99 — also cache the last captured JPEG so the deep-pass closure can
        # send the SAME bytes to the vision endpoint without re-reading from
        # tmpfs (and without re-encoding the frame).
        _glast = {"id": None, "jpeg": None, "last_retention": 0.0}
        # Black-frame heal bookkeeping (see GUARD_BLACK_* above): a run counter so
        # a single fluke frame doesn't trigger a re-acquire, and a monotonic
        # timestamp so re-acquires are throttled.
        _gheal = {"black_run": 0, "last_t": 0.0}
        # Last known camera frame width (px). Used to horizontally mirror the
        # bbox center passed to look_at_image when body-yaw inversion is active,
        # so head twists track in the *same* rotational sense as base yaws
        # (avoids the "head inverse of base" symptom).
        _gframe = {"w": 1280, "h": 720}
        # Previous app-side body yaw — used so the post-stop head scan starts in
        # the SAME rotational direction the torso just panned (not opposite).
        _prev_app_yaw = {"v": None}
        # Sweep extent (rad, abs) for clamping person-centering pans.
        _extent = {"rad": 0.6}

        def _pan_to(body_yaw: float, head_hint, dur: float, *, scan: bool = True) -> None:
            if reachy is None or self._motor_estop.is_set():
                return
            try:
                import math
                # Apply the base-yaw correction gain (camera-calibrated when
                # available; otherwise the invert-only default). The gain carries
                # SIGN (a base that turns the wrong way -> negative gain) and
                # MAGNITUDE (under-rotation -> gain > 1). Clamp the result to the
                # safe command range so a bad gain can never drive the base wild.
                sent_yaw = body_yaw * _ycal["gain"]
                sent_yaw = max(-_orch()._PAN_ANGLE_MAX_RAD,
                               min(_orch()._PAN_ANGLE_MAX_RAD, sent_yaw))
                # Direction of this pan in APP convention (before gain).
                prev = _prev_app_yaw["v"]
                app_delta = 0.0 if prev is None else (float(body_yaw) - float(prev))
                _prev_app_yaw["v"] = float(body_yaw)
                # Physical / SDK-frame pan direction (after gain). Head commands
                # must use THIS sign — using app_delta alone made head swing
                # opposite the body whenever gain < 0 (the default invert).
                phys_delta = float(app_delta) * float(_ycal["gain"])

                # Pitch for this look (numeric slider = absolute deg; string hint
                # = coarse up/down/level).
                if isinstance(head_hint, (int, float)) and not isinstance(head_hint, bool):
                    pdeg = float(head_hint)
                else:
                    pdeg = self._HEAD_HINT_PITCH_DEG.get(head_hint or "level", 0.0)

                # Head pose yaw is NOT body-relative on this SDK path: yaw=0 keeps
                # the face world-forward while the turntable moves, which LOOKS
                # like head CW / torso CCW. Co-rotation = head yaw tracks the
                # same absolute angle we command on the body (sent_yaw).
                body_yaw_deg = math.degrees(sent_yaw)
                # Stay inside head joint comfort (~±65°) and cable limit vs body.
                body_yaw_deg = max(-60.0, min(60.0, body_yaw_deg))
                head_locked = self._guard_head_pose(
                    pitch_deg=pdeg, yaw_deg=body_yaw_deg)

                _orch().log.info(
                    "guard pan -> body_yaw=%.2f (sent=%.2f, gain=%.2f) "
                    "[head yaw=%.1f° co-rotate with body]",
                    body_yaw, sent_yaw, _ycal["gain"], body_yaw_deg)
                # Remember where we're looking so the next capture's gallery
                # sidecar records the angle this frame was shot from (app-side).
                _gpos["body_yaw"] = body_yaw
                _gpos["head_hint"] = head_hint
                # Drive the BASE explicitly via the dedicated SetBodyYawCmd
                # (set_target_body_yaw) — the live robot showed the base NOT
                # moving when body_yaw rode inside the interpolated goto_target
                # task (the daemon appears to ignore the task's body_yaw with
                # automatic_body_yaw off), so command the turntable directly.
                set_yaw = getattr(reachy, "set_target_body_yaw", None)
                if callable(set_yaw):
                    try:
                        set_yaw(sent_yaw)
                    except Exception:
                        _orch().log.debug("set_target_body_yaw failed (non-fatal)",
                                  exc_info=True)
                # Duration: prefer optional guard.settings.torso_pan_time_s; else
                # the patrol's settle/move duration (never a hard-coded 90s).
                torso_dur = float(dur) if (dur and float(dur) > 0) else 2.0
                try:
                    from ..guard import settings as _gs
                    if hasattr(_gs, "torso_pan_time_s"):
                        torso_dur = float(_gs.torso_pan_time_s())
                except Exception:
                    pass
                torso_dur = max(0.3, min(torso_dur, 30.0))  # sane bounds
                if head_locked is not None:
                    reachy.goto_target(
                        head=head_locked, body_yaw=sent_yaw, duration=torso_dur)
                else:
                    reachy.goto_target(body_yaw=sent_yaw, duration=torso_dur)

                # === At-stop head scan (optional — skipped for person-centering) ===
                # Default OFF (n_sweeps=0): co-rotate already faces the pan
                # direction; extra left/right head thrashing read as aggressive
                # (operator 2026-07-12). Opt in via guard.settings if desired.
                # Excursions are around the body-facing absolute yaw, in the
                # SAME physical direction the torso just moved (phys_delta).
                if scan:
                    try:
                        from ..guard import settings as _gs
                        n_sweeps = 0
                        head_total = max(2.5, min(6.0, torso_dur * 1.2))
                        if hasattr(_gs, "head_sweeps_per_stop"):
                            n_sweeps = int(_gs.head_sweeps_per_stop())
                        if hasattr(_gs, "head_sweep_time_s"):
                            head_total = float(_gs.head_sweep_time_s())
                        HEAD_YAW_EXT_DEG = 12.0  # smaller excursion if re-enabled
                        if abs(phys_delta) < 1e-9:
                            sweep_dir = 1.0
                        else:
                            sweep_dir = 1.0 if phys_delta > 0 else -1.0
                        # Absolute head yaws (same frame as body_yaw_deg).
                        first_deg = max(-60.0, min(60.0,
                            body_yaw_deg + sweep_dir * HEAD_YAW_EXT_DEG))
                        second_deg = max(-60.0, min(60.0,
                            body_yaw_deg - sweep_dir * HEAD_YAW_EXT_DEG))
                        head_first = self._guard_head_pose(
                            pitch_deg=pdeg, yaw_deg=first_deg)
                        head_second = self._guard_head_pose(
                            pitch_deg=pdeg, yaw_deg=second_deg)
                        head_neutral = self._guard_head_pose(
                            pitch_deg=pdeg, yaw_deg=body_yaw_deg)

                        if (n_sweeps > 0 and head_total > 0
                                and head_first is not None
                                and head_second is not None):
                            per_half = head_total / (n_sweeps * 2.0)
                            for i in range(n_sweeps):
                                _orch().log.info(
                                    "guard patrol head sweep %d/%d -> %+.1f deg "
                                    "(body_face=%.1f°, phys_dir=%+.0f)",
                                    i + 1, n_sweeps, first_deg, body_yaw_deg,
                                    sweep_dir)
                                reachy.goto_target(
                                    head=head_first, body_yaw=sent_yaw,
                                    duration=per_half)
                                _orch().log.info(
                                    "guard patrol head sweep %d/%d -> %+.1f deg "
                                    "(body_face=%.1f°)",
                                    i + 1, n_sweeps, second_deg, body_yaw_deg)
                                reachy.goto_target(
                                    head=head_second, body_yaw=sent_yaw,
                                    duration=per_half)
                            if head_neutral is not None:
                                reachy.goto_target(
                                    head=head_neutral, body_yaw=sent_yaw,
                                    duration=min(1.0, per_half))
                    except Exception:
                        _orch().log.debug("guard head sweep sequence failed (non-fatal)",
                                  exc_info=True)

                # DIAGNOSTIC (panorama bug): after the move settles, read the
                # robot back to see whether the base actually rotated. The SDK has
                # NO get_current_body_yaw and get_current_joint_positions returns
                # only the HEAD/antenna joints (the base yaw is NOT among them), so
                # we derive the head pose's world yaw from get_current_head_pose
                # (4x4) as the best available proxy and log the raw head joints
                # alongside. Best-effort; cheap client RPCs, never a motor command.
                try:
                    import numpy as _np
                    head_yaw = None
                    try:
                        pose_now = _np.asarray(reachy.get_current_head_pose())
                        if pose_now.shape == (4, 4):
                            head_yaw = float(_np.arctan2(pose_now[1, 0],
                                                         pose_now[0, 0]))
                    except Exception:
                        head_yaw = None
                    heads, _ant = reachy.get_current_joint_positions()
                    _orch().log.info(
                        "guard pan readback: commanded_body_yaw=%.3f "
                        "head_pose_yaw=%s head_joints=%s",
                        body_yaw,
                        ("%.3f" % head_yaw) if head_yaw is not None else "n/a",
                        [round(h, 3) for h in heads] if heads else "n/a")
                except Exception:
                    _orch().log.debug("guard pan readback failed (non-fatal)",
                              exc_info=True)
            except Exception:
                _orch().log.debug("guard pan_to failed (non-fatal)", exc_info=True)

        def _maybe_heal_black(frame) -> None:
            """Self-heal a stalled camera. A short RUN of near-black frames (mean
            brightness below GUARD_BLACK_MEAN — far under a merely-dark night
            room) means the pipeline died, so re-acquire daemon media (throttled)
            to restart it. Best-effort; never raises. Called on every grab so an
            unattended guard recovers a dead camera on its own."""
            try:
                import numpy as np
                mean = 0.0 if frame is None else float(np.asarray(frame).mean())
            except Exception:
                return
            run, last_t, do_heal = _orch()._guard_black_heal_decision(
                mean, _gheal["black_run"], _gheal["last_t"], _orch().time.monotonic())
            _gheal["black_run"] = run
            _gheal["last_t"] = last_t
            if not do_heal:
                return
            _orch().log.warning("guard: %d consecutive near-black frames (mean=%.1f) — "
                        "re-acquiring camera media to heal the pipeline",
                        run, mean)
            try:
                from ..subconscious.service import hold_media, reset_media_hold
                reset_media_hold()
                hold_media(5.0)               # POST /api/media/acquire; never raises
            except Exception:
                _orch().log.debug("guard camera heal re-acquire failed", exc_info=True)

        def _grab_frame():
            """Grab one BGR frame (or None). Runs the black-frame heal check so
            EVERY read — capture or stream refresh — feeds pipeline recovery."""
            if reachy is None:
                return None
            try:
                frame = reachy.media.get_frame()
            except Exception:
                _orch().log.debug("guard get_frame failed (non-fatal)", exc_info=True)
                return None
            _maybe_heal_black(frame)
            if frame is not None:
                try:
                    _gframe["w"] = int(frame.shape[1])
                    _gframe["h"] = int(frame.shape[0])
                except Exception:
                    pass
            return frame

        def _capture_frame():
            """Grab a BGR frame, publish it to the live contract AND the durable
            gallery, return it. Called once per pan (detection cadence)."""
            frame = _grab_frame()
            if frame is None:
                return None
            try:
                import cv2
                ok, buf = cv2.imencode(".jpg", frame)
                if ok:
                    jpeg = buf.tobytes()
                    self._publish_camera_frame(jpeg)
                    _glast["jpeg"] = jpeg  # M99 — deep pass reuses these bytes
                    # Also persist this frame (at the current look position) to
                    # the durable gallery — same bytes, no re-encode.
                    if gallery is not None:
                        _glast["id"] = gallery.save(
                            jpeg,
                            ts=_orch().time.time(),
                            body_yaw=_gpos["body_yaw"],
                            head_hint=_gpos["head_hint"],
                        )
                        # M100 — run the full detection-aware retention sweep
                        # (age + disk, never pinned / not-yet-analyzed) at most
                        # once a minute; save() itself only enforces the cheap
                        # per-frame count/disk backstop.
                        now_t = _orch().time.time()
                        if now_t - _glast["last_retention"] >= 60.0:
                            _glast["last_retention"] = now_t
                            try:
                                gallery.sweep_retention()
                            except Exception:
                                _orch().log.debug("guard gallery retention sweep failed "
                                          "(non-fatal)", exc_info=True)
            except Exception:
                _orch().log.debug("guard frame publish failed (non-fatal)", exc_info=True)
            return frame

        def _publish_stream_frame() -> None:
            """Refresh ONLY the live camera contract (no gallery save, no detect)
            so the MJPEG stream stays fluid between pans. Same patrol thread as
            _capture_frame — no new camera-reader concurrency."""
            frame = _grab_frame()
            if frame is None:
                return
            try:
                import cv2
                ok, buf = cv2.imencode(".jpg", frame)
                if ok:
                    self._publish_camera_frame(buf.tobytes())
            except Exception:
                _orch().log.debug("guard stream refresh failed (non-fatal)", exc_info=True)

        _label_blacklist = _orch()._guard_label_blacklist()

        def _detect(frame):
            if frame is None:
                return []
            try:
                # Always deep_scan on patrol captures. Haar alone often misses
                # people (profile, distance, partial body); YOLO only ran when
                # Haar hit first, so gallery frames could look occupied while
                # detections stayed empty. Patrol cadence is slow (~settle +
                # pan_interval), so paying ~2–3s for YOLOv8n per look is fine.
                # TieredDetector still degrades to Haar-only if YOLO is unavailable.
                dets = detector.detect(frame, deep_scan=True)
            except Exception:
                _orch().log.debug("guard detect failed (non-fatal)", exc_info=True)
                return []
            # Issue #43 — record every label in the gallery first, then drop
            # announce/lock-on labels. A real cat stays in the evidence store;
            # face boxes stay available for pitch centering.
            try:
                dets = _orch()._annotate_then_filter_detections(
                    dets, gallery=gallery, eid=_glast["id"],
                    blacklist=_label_blacklist)
            except Exception:
                _orch().log.debug("guard gallery annotate failed (non-fatal)", exc_info=True)
                dets = _orch()._filter_alert_detections(dets, _label_blacklist)
            # Right antenna: step up on person, down when clear (2–3 hits → full).
            if _guard_ants is not None and not self._motor_estop.is_set():
                try:
                    from ..guard.antennas import detections_include_person
                    if _guard_ants.note_person(detections_include_person(dets)):
                        _guard_ants.apply(reachy)
                except Exception:
                    _orch().log.debug("guard antenna CV update failed (non-fatal)",
                              exc_info=True)
            return dets

        def _center_on_target(det, *, steps: int = 3) -> None:
            """Closed-loop body+head nudges until the target is near center.

            ``_track`` does one look-at + pan; we re-detect between steps so
            the motion follows the live bbox (person or animal). Best-effort.
            """
            if reachy is None or det is None:
                return
            try:
                from ..guard.patrol import same_track_label
                want = str(getattr(det, "label", "") or "")
                current = det
                for i in range(max(1, int(steps))):
                    try:
                        _track(current)
                    except Exception:
                        pass
                    x, y, w, h = getattr(current, "bbox", (0, 0, 1, 1))
                    fw = float(_gframe.get("w") or 1280)
                    cx = float(x) + float(w) / 2.0
                    offset = (cx / max(fw, 1.0)) - 0.5
                    if abs(offset) < 0.05:
                        _orch().log.info(
                            "guard center-on-target: step %d centered %r (off=%.2f)",
                            i + 1, want, offset)
                        break
                    frame = _capture_frame()
                    dets = _detect(frame) if frame is not None else []
                    matches = [
                        d for d in (dets or [])
                        if same_track_label(want, getattr(d, "label", None))
                    ]
                    if not matches:
                        break
                    current = max(
                        matches,
                        key=lambda d: (
                            (getattr(d, "bbox", (0, 0, 0, 0))[2] or 0)
                            * (getattr(d, "bbox", (0, 0, 0, 0))[3] or 0)
                        ),
                    )
            except Exception:
                _orch().log.debug("guard center-on-target failed (non-fatal)",
                          exc_info=True)

        def _on_target_lockon(detections) -> None:
            """Once per lock-on: center body/head on the target.

            Person *and* animals (dog/cat/…) — detection used to badge-lock
            animals but skip the body follow, so Guard kept sweeping.
            Antenna flourish stays person-only.
            """
            if reachy is None or self._motor_estop.is_set():
                return
            try:
                dets = [d for d in (detections or []) if d is not None]
                if dets:
                    best = max(
                        dets,
                        key=lambda d: (
                            (getattr(d, "bbox", (0, 0, 0, 0))[2] or 0)
                            * (getattr(d, "bbox", (0, 0, 0, 0))[3] or 0)
                        ),
                    )
                    _center_on_target(best, steps=2)
                from ..guard.antennas import detections_include_person
                if detections_include_person(dets) and _guard_ants is not None \
                        and not self._motor_estop.is_set():
                    _guard_ants.flourish_lockon(
                        reachy, sleep=_orch().time.sleep, cycles=1, half_s=0.35)
            except Exception:
                _orch().log.debug("guard lock-on gesture failed (non-fatal)",
                          exc_info=True)

        def _deep_pass(detections):
            """M99 — run the LLM-vision deep pass on the last captured frame and
            write the detector+LLM CONSENSUS to that frame's gallery sidecar.

            Best-effort + fully failure-isolated: the patrol's PatrolController
            already budgets + gates this (it only calls us when the endpoint is
            configured-worthy and budget remains), and wraps the call so any
            raise here NEVER disturbs the M98 alarm / alert / expression that
            fires in _on_detection. We additionally swallow everything here.

            Consensus semantics (see guard.gallery): the detector's labels are
            stored under `_yolo`; if the LLM returns a verdict it TRUMPS the
            detector (replaces `detections`) and the frame is `verified` (>=1
            shared label) or `disputed` (no overlap). If the deep pass yields no
            verdict (endpoint unconfigured / error / unparseable) the frame is
            stamped `preliminary` and the detector's detections are kept."""
            if gallery is None or not _glast.get("id"):
                return None
            jpeg = _glast.get("jpeg")
            if not jpeg:
                return None
            client = _orch()._get_guard_vision_llm()
            if client is None:
                return None
            try:
                yolo_dicts = [_orch()._det_to_dict(d) for d in detections]
                verdict = client.verify(jpeg)  # None when unconfigured / failed
                llm_labels = verdict.labels if verdict is not None else None
                llm_desc = verdict.description if verdict is not None else ""
                gallery.annotate_consensus(
                    _glast["id"],
                    yolo_detections=yolo_dicts,
                    llm_labels=llm_labels,
                    llm_description=llm_desc,
                )
                return verdict
            except Exception:
                _orch().log.debug("guard deep pass failed (non-fatal)", exc_info=True)
                return None

        def _announce(text: str) -> None:
            # TTS-ONLY (no body primitive): the subconscious speaks but does not
            # move motors while the patrol thread is the motor driver.
            try:
                self._enqueue_announce_desire(
                    text, reason="guard", with_primitive=False,
                )
            except Exception:
                _orch().log.debug("guard announce failed (non-fatal)", exc_info=True)

        def _track(det) -> None:
            """Keep the lock-on target in frame: head look-at + body nudge.

            Automatic body yaw is OFF during patrol, so look_at_image alone
            only twitches the Stewart head and the turntable keeps sweeping.
            A small clamped pan (same sense as look-at / center-on-target)
            is what actually holds a dog or person.
            """
            if reachy is None or det is None or self._motor_estop.is_set():
                return
            try:
                x, y, w, h = det.bbox
                fw = float(_gframe.get("w") or 1280)
                cx = float(x) + float(w) / 2.0
                cy = float(y) + float(h) / 2.0
                look_x = cx
                if _orch()._guard_body_yaw_inverted():
                    look_x = fw - cx
                try:
                    reachy.look_at_image(look_x, cy)
                except Exception:
                    _orch().log.debug("guard track look_at_image failed (non-fatal)",
                              exc_info=True)
                if fw <= 1:
                    return
                offset = (cx / fw) - 0.5
                if abs(offset) < 0.05:
                    return
                app_yaw = float(_gpos.get("body_yaw") or 0.0)
                app_step = max(-0.14, min(0.14, -offset * 0.35))
                ext = float(_extent.get("rad") or 0.6)
                new_app = max(-ext, min(ext, app_yaw + app_step))
                _pan_to(new_app, _gpos.get("head_hint") or "level",
                        0.7, scan=False)
            except Exception:
                _orch().log.debug("guard track failed (non-fatal)", exc_info=True)

        def _play_primitive(name: str) -> None:
            # Idle expression between patrol moves: enqueue a MotionDesire for
            # the subconscious (motor owner) to play. NOTE (M86.2): while guard
            # is engaged the subconscious is motor-PAUSED, so this carries no
            # announce_text and therefore executes as a no-op (the patrol thread
            # is the genuine sole motor driver; we no longer let a subconscious
            # primitive move during a patrol). The enqueue is kept harmless +
            # cheap so PatrolController's contract is unchanged; the idle
            # expression simply doesn't render while paused. The pan/track moves
            # this thread issues directly remain the only motion in guard mode.
            try:
                self.queue.enqueue(MotionDesire(
                    source="reaction", intent="calm", prosody="calm",
                    intensity=0.3, duration_hint_s=1.0, interruptible=True,
                    primitives=[name],
                ))
            except Exception:
                _orch().log.debug("guard play_primitive failed (non-fatal)", exc_info=True)

        def _reset_head_to_neutral() -> None:
            # Reset head to neutral (level, center) after guard expression.
            # Avoids the "head facing down" problem when expressions end.
            try:
                pose = self._guard_head_pose_for_hint("level")
                _pan_to(0.0, pose, 1.0)
            except Exception:
                _orch().log.debug("reset head to neutral failed (non-fatal)", exc_info=True)

        def _center_to_neutral() -> None:
            # "Stand up straight": square the robot to a clean neutral posture —
            # head UP, antennas raised slightly, facing FORWARD (body_yaw 0) — as
            # the sweep crosses centre, before any further patrol motion. Runs on
            # the patrol thread (sole motor driver in guard), so it's race-free
            # with the pan/track moves. The head-up amount + antenna angle are
            # operator-tunable (guard.settings, read live each call so a
            # dashboard tweak lands on the next centre). Best-effort: never wedge
            # the patrol.
            if reachy is None:
                return
            try:
                from ..guard import settings as _gs
                head_up = _gs.neutral_head_up()        # pitch degrees (0 = level)
                antenna_angle = _gs.neutral_antenna_angle()  # splay magnitude (rad)
            except Exception:
                head_up, antenna_angle = 0.0, 0.1745
            try:
                # Head (pitch up / level) + symmetric antenna splay [-a, +a] +
                # facing forward (yaw 0), in one atomic goto_target.
                pose = self._guard_head_pose_up(head_up)
                _kw = {"head": pose, "body_yaw": 0.0, "duration": 1.0}
                try:
                    from ..behaviours import antenna as antenna_mod
                    if antenna_mod.allow_writes():
                        _kw["antennas"] = [-antenna_angle, antenna_angle]
                except Exception:
                    pass
                reachy.goto_target(**_kw)
            except Exception:
                _orch().log.debug("guard center-to-neutral failed (non-fatal)",
                          exc_info=True)

        def _trigger_light_alarm() -> None:
            # M98 — fire the whole-house intruder light alarm on a person/body
            # lock-on (alongside the announce + emotion above). Flag-gated
            # DEFAULT OFF (REACHY_GUARD_LIGHT_ALARM); ships dark. Best-effort +
            # failure-isolated: light_alarm.trigger_alarm launches the strobe on
            # its OWN daemon thread and returns immediately, so this never blocks
            # the patrol loop, and any HA error inside is swallowed there. The
            # strobe runs only WHILE guard stays engaged (and the patrol isn't
            # stopping) — should_continue is polled before each flip so a guard
            # disengage / sleep / e-stop ends the strobe promptly, then restores.
            try:
                from ..integrations import ha_client
                from ..guard import light_alarm

                # Capture the CURRENT light state from HA *before* we trigger
                # any changes in the pulsating/strobe sequence. We snapshot
                # exactly at detection/lock-on time and pass it through so
                # restore (on timeout or guard end) puts lights back to the
                # pre-alarm levels/state.
                lights_snapshot = None
                try:
                    rsp = ha_client.get_states()
                    if rsp.get("ok"):
                        lights_snapshot = light_alarm.enumerate_lights(
                            rsp.get("data") or [])
                except Exception:
                    _orch().log.debug("light alarm: pre-trigger state capture failed (will let alarm do its own)",
                              exc_info=True)

                light_alarm.trigger_alarm(
                    should_continue=lambda: (
                        self._guard_mode_active
                        and not self._guard_stop.is_set()
                        and not self._stop.is_set()
                    ),
                    pre_captured_lights=lights_snapshot,
                )
            except Exception:
                _orch().log.debug("guard light alarm trigger failed (non-fatal)",
                          exc_info=True)

        def _burst_capture_and_annotate(detections) -> None:
            # M103 — one burst frame: reuse the EXISTING gallery capture path
            # (_capture_frame saves the JPEG + sets _glast["id"]) and then
            # annotate THAT frame with the triggering detection's labels, so the
            # frame carries a detection and M100's detection-aware retention
            # KEEPS it (an annotated, non-empty-detections frame HAS a
            # detection). We annotate with the lock-on detections directly rather
            # than re-running the detector each tick — the burst documents the
            # SAME event the patrol locked onto, and re-detecting here would
            # open a second motor/camera consumer cadence off the patrol thread.
            # Best-effort: the gallery is the only side effect and is itself
            # no-raise; anything else is swallowed so a burst tick can never
            # wedge the daemon thread (and run_burst_capture swallows too).
            frame = _capture_frame()
            # Snapshot the gallery id immediately after capture — _capture_frame
            # sets _glast["id"] as a side-effect, but the patrol thread may
            # overwrite it before we reach the annotate call.
            burst_id = _glast.get("id")
            if frame is None or burst_id is None:
                return
            if gallery is not None:
                try:
                    gallery.annotate(burst_id, [_orch()._det_to_dict(d) for d in detections])
                except Exception:
                    _orch().log.debug("guard burst annotate failed (non-fatal)",
                              exc_info=True)

        def _start_burst_capture(detections) -> None:
            # M103 — fire the capture burst on a daemon thread on a person/body
            # lock-on (alongside the announce + emotion + M98 alarm above). The
            # flag is DEFAULT ON (a security event should be richly documented);
            # only an explicit falsey REACHY_GUARD_BURST_CAPTURE restores the
            # historical single-capture-per-lock-on behaviour. Best-effort +
            # failure-isolated: trigger_burst_capture spawns its OWN daemon
            # thread and returns immediately, so this never blocks the patrol;
            # the burst runs only WHILE guard stays engaged (and the patrol isn't
            # stopping) — should_continue is polled before each frame so a guard
            # disengage / sleep / e-stop ends the burst promptly.
            try:
                from ..guard import patrol as _patrol
                _patrol.trigger_burst_capture(
                    _burst_capture_and_annotate,
                    detections,
                    should_continue=lambda: (
                        self._guard_mode_active
                        and not self._guard_stop.is_set()
                        and not self._stop.is_set()
                    ),
                )
            except Exception:
                _orch().log.debug("guard burst capture trigger failed (non-fatal)",
                          exc_info=True)

        def _play_guard_emotion(name: str) -> None:
            # Intruder-alert expression: play a named emotion DIRECTLY on the
            # shared robot handle. Unlike _play_primitive (which enqueues for the
            # motor-paused subconscious and so no-ops in guard), this runs on the
            # patrol thread — the SOLE motor driver while guard is engaged — so a
            # single writer issues it; race-free by the same invariant as the
            # pan/track moves this thread already makes. Best-effort: a missing
            # primitive name or a play hiccup must never wedge the patrol.
            if reachy is None:
                return
            try:
                from ..expression.primitives import PrimitiveRegistry
                from ..subconscious.motion_executor import build_move
                prim = PrimitiveRegistry().get(name)
                kind = prim.kind if prim is not None else "emotion"
                move = build_move(name, kind)
                try:
                    from ..expression.animation_audio import play_sound_for
                    _sound = play_sound_for(name, context="guard_detect")
                except Exception:
                    _sound = True
                try:
                    reachy.play_move(move, sound=_sound)
                except TypeError:
                    reachy.play_move(move)
                # After emotion finishes, sleep so the pose settles.
                _orch().time.sleep(2.0)
                # Activity diary: record the guard emotion + head end-state +
                # whether sidecar SFX was enabled for this play. Best-effort.
                try:
                    from ..behaviours.activity_diary import log_activity
                    log_activity(primitive=name, kind=kind, mode="guard",
                                 source="guard", intent="alert",
                                 sound_played=bool(_sound))
                except Exception:
                    _orch().log.debug("guard diary log failed (non-fatal)", exc_info=True)
                # Then reset head to neutral.
                _reset_head_to_neutral()
            except Exception:
                _orch().log.debug("guard alert emotion %r failed (non-fatal)", name,
                          exc_info=True)

        # M86.3 — everything from here is wrapped so automatic body yaw is
        # RESTORED on EVERY exit path (controller-build failure, normal stop,
        # sleep/stop teardown, or an unexpected error). A normal wake afterwards
        # must behave exactly as before — conversation + expression motion rely
        # on auto body yaw being on.
        # Ensure finally can always reference antennas even if setup aborts early.
        if "_guard_ants" not in locals():
            _guard_ants = None
        try:
            # M24/bug8 — read the cadence env FIRST, INSIDE the try. A malformed
            # REACHY_GUARD_SETTLE_S/REACHY_GUARD_BASE_DELAY_S raises ValueError
            # here; doing it before the disable (and inside the try) means we
            # never leave auto body yaw OFF on a bad env — we just abort the
            # patrol and the finally restores (a harmless re-enable).
            settle_s, base_delay = _orch()._guard_cadence()
            # M86.3 — DISABLE automatic body yaw for the duration of the patrol
            # (see the block comment above). First motor command; paired with the
            # finally's restore below.
            self._guard_yaw_restore_pending = True
            self._set_automatic_body_yaw(reachy, False)
            # Vacation mode: when guard-on-boot is set (or REACHY_GUARD_CONTINUOUS=1),
            # scan CONTINUOUSLY at base cadence instead of the "bored guard"
            # exponential backoff (which relaxes toward once/day) — an active
            # sentry must keep sweeping. A huge brisk window means the backoff
            # exponent never climbs, so every position is revisited on the base
            # cadence indefinitely. Default (casual alexa guard) keeps the backoff.
            try:
                from ..guard import boot as _guard_boot
                _continuous = (_guard_boot.enabled()
                               or _orch().os.environ.get("REACHY_GUARD_CONTINUOUS", "") == "1")
            except Exception:
                _continuous = False
            _brisk_len = 10 ** 9 if _continuous else None
            # Operator controls (persistent, dashboard-tunable): the ACTUAL pause
            # between pans, the expression-on-detection toggle + eligible pool +
            # order, and stand-up-straight centring. Read fresh each engage so a
            # dashboard change takes effect on the next patrol. Best-effort: a
            # broken read must never abort the patrol — fall back to defaults.
            try:
                from ..guard import settings as _gs
                _pan_interval = _gs.pan_interval_s()
                _pan_angle_deg = _gs.pan_angle_deg()
                _express = _gs.express_on_detection()
                _express_emotions = _gs.express_emotions()
                _express_order = _gs.express_order()
                _stand_straight = _gs.stand_up_straight()
                # Optional announce knobs (may be absent on older settings modules).
                _announce_on_det = bool(getattr(
                    _gs, "announce_on_detection", lambda: True)())
                _announce_text = str(getattr(
                    _gs, "detection_announce_text",
                    lambda: "Intruder detected, notifying owner of intrusion, uploading images")()
                    or "Intruder detected, notifying owner of intrusion, uploading images")
            except Exception:
                _orch().log.debug("guard settings read failed; using defaults",
                          exc_info=True)
                _pan_interval, _pan_angle_deg, _express = 60.0, 34.0, True
                _express_emotions, _express_order = list(DEFAULT_ALERT_EMOTIONS), "random"
                _stand_straight = True
                _announce_on_det = True
                _announce_text = "Intruder detected, notifying owner of intrusion, uploading images"
            # The configured pause IS the patrol's base inter-move cadence; the
            # configured angle is the sweep's yaw extent each side of centre.
            base_delay = _pan_interval
            _sweep_plan = build_sweep_plan(yaw_extent=math.radians(_pan_angle_deg))
            try:
                _extent["rad"] = max(
                    (abs(float(p[0])) for p in _sweep_plan), default=0.6)
            except Exception:
                _extent["rad"] = math.radians(_pan_angle_deg)
            # M99 — deep-pass budget per sweep (env, default 3; <=0 disables the
            # deep pass) and the worthiness predicate that defers 'quiet'-only
            # frames (a parked car) — both read fresh on each engage.
            try:
                _deep_pass_budget = int(
                    _orch().os.environ.get("REACHY_VISION_DEEPPASS_PER_SWEEP", "3"))
            except (TypeError, ValueError):
                _deep_pass_budget = 3
            from ..guard.vision import is_deep_pass_candidate as _guard_is_deep_pass_worthy
            _orch().log.info("guard patrol cadence: settle=%.1fs pan_interval=%.1fs "
                     "pan_angle=%.0f° continuous=%s express=%s order=%s stand_straight=%s",
                     settle_s, base_delay, _pan_angle_deg, _continuous, _express,
                     _express_order, _stand_straight)
            try:
                controller = PatrolController(
                    pan_to=_pan_to,
                    capture_frame=_capture_frame,
                    detect=_detect,
                    announce=_announce,
                    track=_track,
                    play_primitive=_play_primitive,
                    play_emotion=_play_guard_emotion,
                    sleep=_orch().time.sleep,
                    now=_orch().time.monotonic,
                    sweep_plan=_sweep_plan,
                    settle_s=settle_s,
                    base_delay=base_delay,
                    brisk_sweep_len=_brisk_len,
                    # On a detection the patrol announces + head-tracks the
                    # person; it returns to panning after lost-timeout without a
                    # match, or after track_max_s even if still visible (so a
                    # person in frame cannot freeze the sweep forever).
                    track_lost_timeout_s=float(
                        _orch().os.environ.get("REACHY_GUARD_TRACK_TIMEOUT_S", "30")),
                    # Hold the target for a few minutes, not 20s — a dog/person
                    # still in frame should stay locked, not resume sweeping.
                    track_max_s=float(
                        _orch().os.environ.get("REACHY_GUARD_TRACK_MAX_S", "180")),
                    track_poll_s=float(
                        _orch().os.environ.get("REACHY_GUARD_TRACK_POLL_S", "2")),
                    track_return_announce="All clear. Returning to patrol.",
                    idle_primitive="attentive1",
                    # First lock-on (person or animal): center body/head on
                    # them, then antenna flourish if a person.
                    on_lock_on=_on_target_lockon,
                    # Operator controls (guard.settings).
                    alert_emotions=_express_emotions,
                    express_on_detection=_express,
                    express_order=_express_order,
                    stand_up_straight=_stand_straight,
                    announce_on_detection=_announce_on_det,
                    alert_text=_announce_text,
                    center_to_neutral=_center_to_neutral,
                    # M98 — intruder light alarm (flag-gated, default OFF; ships
                    # dark). Fired once per lock-on, in parallel with the alert
                    # announce + emotion. trigger_alarm itself is a no-op unless
                    # REACHY_GUARD_LIGHT_ALARM is set, so this is byte-for-byte
                    # inert until the operator flips the flag live.
                    trigger_light_alarm=_trigger_light_alarm,
                    # M103 — detection burst-capture (rich event record). On a
                    # lock-on, capture a frame every REACHY_GUARD_BURST_INTERVAL_S
                    # for up to REACHY_GUARD_BURST_MAX_S, each saved via the same
                    # gallery path AND annotated with the triggering detection's
                    # labels so M100 retention keeps them. Runs on its own daemon
                    # thread (off the patrol/alarm hot path), debounced to one
                    # burst per lock-on. DEFAULT ON (REACHY_GUARD_BURST_CAPTURE);
                    # a falsey value restores the single-capture-per-lock-on
                    # behaviour byte-for-byte.
                    start_burst_capture=_start_burst_capture,
                    # M99 — guard vision DEEP PASS (user-provided LLM endpoint).
                    # deep_pass writes the detector+LLM consensus to the gallery
                    # sidecar; is_deep_pass_worthy defers 'quiet'-only frames (a
                    # parked car) per guard.vision.gate_ignore_labels; the budget
                    # caps deep passes per sweep (env, default 3). The closure is
                    # inert until the endpoint is configured + the enable toggle
                    # is on — DEFAULT UNCONFIGURED, so this is byte-for-byte
                    # detector-only until the operator opts in.
                    deep_pass=_deep_pass,
                    is_deep_pass_worthy=_guard_is_deep_pass_worthy,
                    deep_pass_per_sweep=_deep_pass_budget,
                    # M102 — consume WebUI manual pan requests (left/right/center)
                    # at the top of each sweep step and steer the sweep to the
                    # matching extreme/centre cooperatively. The contract is
                    # written by POST /guard/pan; reading it here is the patrol's
                    # only manual-pan surface (no second motor owner).
                    consume_pan_request=_orch().live_contracts.consume_pan_request,
                    consume_look_at_request=_orch().live_contracts.consume_look_at_request,
                    on_look_at=self._look_at_patrol_oneshot,
                    # Patrol on/off toggle (WebUI guard controls). Read the
                    # sticky flag each sweep step: when OFF the patrol holds
                    # position (still watches + honours manual pan) instead of
                    # auto-panning. Absent flag => ON, so default behaviour is
                    # unchanged. Reading it here is cooperative (no motor owner).
                    patrol_enabled_get=_orch().live_contracts.read_patrol_enabled,
                    # Head-pitch override (WebUI head-pitch slider). Read the
                    # sticky pitch each sweep step; when set the patrol applies it
                    # as the head pose on every pan (a numeric head hint, built
                    # into a real create_head_pose by _guard_head_pose_for_hint)
                    # instead of the sweep's coarse up/down cue. None => sweep
                    # controls the head, unchanged. Cooperative (no motor owner).
                    head_pitch_get=_orch().live_contracts.read_head_pitch,
                )
            except Exception:
                _orch().log.exception("guard patrol controller build failed; aborting patrol")
                return

            # Camera closed-loop base-yaw calibration. The base has no position
            # readback, so we measure the realized rotation from the camera and
            # set _ycal['gain'] (sign+magnitude). Head held FLAT during the sweep
            # so only the base motion shifts the scene. Best-effort: a
            # low-confidence / under-rotating base keeps the invert-default gain
            # and logs why (likely a hardware/daemon fault, not a software fix).
            if _orch()._guard_base_calibrate_enabled() and reachy is not None:
                try:
                    from ..guard import base_calibration as _bcal
                    fx = float(_orch().os.environ.get("REACHY_GUARD_CAMERA_FX",
                                              _bcal.DEFAULT_FX))
                    flat = self._guard_head_pose_up(0.0)
                    _set_yaw = getattr(reachy, "set_target_body_yaw", None)
                    _samples = []
                    for _cy in (-0.5, -0.25, 0.0, 0.25, 0.5):
                        try:
                            if callable(_set_yaw):
                                _set_yaw(_cy)
                            reachy.goto_target(head=flat, body_yaw=_cy,
                                               duration=0.6)
                        except Exception:
                            _orch().log.debug("calib step command failed", exc_info=True)
                        _orch().time.sleep(0.8)
                        _samples.append((_cy, _grab_frame()))
                    _gain, _diag = _bcal.calibrate(_samples, fx)
                    if _gain is not None:
                        _ycal["gain"] = _gain
                        _orch().log.info("guard base calibration: gain=%.2f (base realized "
                                 "%.0f%% of command, fx=%.0f, %d/%d steps used)",
                                 _gain,
                                 (_diag.get("realized_fraction") or 0.0) * 100.0,
                                 fx, _diag.get("n_used", 0),
                                 _diag.get("n_total", 0))
                    else:
                        _orch().log.warning("guard base calibration INCONCLUSIVE: %s "
                                    "(keeping gain=%.2f)",
                                    _diag.get("reason", "?"), _ycal["gain"])
                except Exception:
                    _orch().log.debug("guard base calibration failed (non-fatal)",
                              exc_info=True)

            # M101 — idle vision-backfill throttle. We fire the LLM idle pass
            # (deep-pass backfill + burst summaries) only once per N idle waits
            # so it nibbles the archive instead of hammering the endpoint; the
            # counter lives with the patrol loop and resets on each (re)engage.
            _idle_tick = 0
            while self._guard_mode_active and not self._guard_stop.is_set() \
                    and not self._stop.is_set():
                try:
                    controller.step()
                except Exception:
                    _orch().log.exception("guard patrol step raised; continuing")
                # Publish any lock-on transition this step produced so the WebUI
                # "locked on" badge follows the patrol (no-op when unchanged).
                self._publish_guard_lockon(controller)
                # M101 — when CAUGHT UP (the step did not enter/stay in tracking,
                # i.e. no fresh detection is pending) re-run the deep-pass endpoint
                # over preliminary/negative frames + summarise burst sequences.
                # Throttled, endpoint-gated and fully failure-isolated inside the
                # hook, so it is byte-for-byte inert until the M99 endpoint is
                # configured and never disturbs the patrol cadence.
                _idle_tick += 1
                if not controller.tracking \
                        and _idle_tick % _orch()._GUARD_IDLE_VISION_EVERY == 0:
                    self._guard_idle_vision_pass(gallery)
                # Sleep the controller's current backoff delay between steps, but
                # wake promptly on stop so exit/sleep doesn't wait out a long
                # idled-down delay (which can be up to a day). We wait in short
                # GUARD_STREAM_PERIOD_S chunks and refresh the live stream between
                # them so the MJPEG view stays fluid instead of stepping once per
                # sweep (same thread = no new camera-reader concurrency).
                try:
                    # Prefer sleep_after_step: short poll while tracking, backoff
                    # while sweeping (do NOT use base_delay for lock-on).
                    delay = float(controller.sleep_after_step())
                except Exception:
                    try:
                        delay = float(controller.delay)
                    except Exception:
                        delay = 2.0
                stop_now = False
                deadline = _orch().time.monotonic() + delay
                # Mirror the outer loop's stop conditions so the wait can never
                # outlive an exit signalled via _guard_mode_active/_stop (not just
                # _guard_stop) — guarantees termination regardless of which flag
                # ends the patrol.
                # Also cut the wait short when WebUI queues a manual pan
                # (POST /guard/pan): otherwise pan_interval (often 60s+) makes
                # the buttons feel dead even though the contract was written.
                while self._guard_mode_active and not self._stop.is_set():
                    remaining = deadline - _orch().time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        if _orch().live_contracts.read_pan_request() is not None:
                            _orch().log.info(
                                "guard patrol: manual pan pending — waking step now"
                            )
                            break
                    except Exception:
                        _orch().log.debug(
                            "guard patrol: pan-request peek failed (non-fatal)",
                            exc_info=True,
                        )
                    if self._guard_stop.wait(min(_orch().GUARD_STREAM_PERIOD_S, remaining)):
                        stop_now = True
                        break
                    _publish_stream_frame()
                    # Left antenna: mic level, ≤1 Hz, only when level delta moves.
                    # Skip under e-stop — set_target would re-torque limp antennas.
                    if (_guard_ants is not None
                            and not self._motor_estop.is_set()
                            and not self._guard_stop.is_set()):
                        try:
                            if _guard_ants.tick_mic(_orch().time.monotonic()):
                                _guard_ants.apply(reachy)
                        except Exception:
                            _orch().log.debug("guard antenna mic tick failed (non-fatal)",
                                      exc_info=True)
                if stop_now:
                    break
        except Exception:
            # M24/bug8 — the patrol thread MUST NEVER crash the guardian. The
            # per-call try/excepts above already swallow robot errors; this outer
            # net catches a SETUP raise (e.g. a malformed REACHY_GUARD_* value in
            # _guard_cadence()) so the thread exits cleanly via the finally (which
            # restores auto body yaw) instead of dying through the thread
            # excepthook with the SDK left in manual-yaw mode.
            _orch().log.exception("guard patrol loop raised during setup/run; aborting "
                          "(auto body yaw restored in finally)")
        finally:
            # Stow antennas on clean exit only. Under e-stop, apply() would
            # re-command limp/disabled servos and look like "vibrating antennas".
            if (_guard_ants is not None and reachy is not None
                    and not self._motor_estop.is_set()):
                try:
                    _guard_ants.reset(stow=True)
                    _guard_ants.apply(reachy)
                except Exception:
                    _orch().log.debug("guard antennas reset on exit failed", exc_info=True)
            # Hand the base back to the daemon's automatic body-yaw derivation so
            # normal conversation/expression behaviour resumes after guard exits.
            if self._guard_yaw_restore_pending:
                self._set_automatic_body_yaw(reachy, True)
                self._guard_yaw_restore_pending = False
            _orch().log.info("guard patrol loop exiting")

    def _guard_idle_vision_pass(self, gallery) -> None:
        """M101 — one IDLE vision pass: deep-pass backfill + burst summaries.

        Called from the patrol loop ONLY when guard is engaged and CAUGHT UP
        (the controller is not tracking a live detection) and only every Nth
        idle cycle (``_GUARD_IDLE_VISION_EVERY``). It hands the session gallery
        and the shared M99 client to ``guard.vision_backfill.run_idle_pass``,
        which:
          * re-runs the deep-pass endpoint over preliminary/negative frames,
            prioritising those nearest existing detections, so the archive
            converges on LLM verdicts (budget REACHY_VISION_BACKFILL_PER_IDLE);
          * summarises M103 burst sequences that contain a detection.

        ENDPOINT-GATED + best-effort: the whole pass is a no-op unless the M99
        endpoint is configured (master enable + URL + model), and EVERY failure
        is swallowed here so an idle pass can NEVER disturb the patrol cadence,
        the alarm, or the deep pass that runs on the hot path. Surgical hook:
        ONE method + one call site (a sibling worker also edits this file)."""
        if gallery is None:
            return
        try:
            client = _orch()._get_guard_vision_llm()
            if client is None:
                return
            from ..guard import vision_backfill as _vbf
            _vbf.run_idle_pass(gallery, client)
        except Exception:
            _orch().log.debug("guard idle vision pass failed (non-fatal)", exc_info=True)

    def _prebuild_guard_alert_cache(self, *, synth_fn=None) -> None:
        """Synth the current guard phrase bank under the system voice."""
        from ..tts import guard_cache as gcache
        from ..tts.announce_policy import system_capability_announce_voice
        from ..tts.engines import get_engine

        voice = system_capability_announce_voice()
        if not voice:
            return
        if synth_fn is None:
            _engine_id, eng = get_engine("piper")
            synth_fn = lambda text, vid, _e=eng: _e.synthesize_to_wav(text, voice=vid)
        phrases = gcache.cached_alert_phrases()
        gcache.ensure_cached(phrases, voice, synth_fn=synth_fn)
        self._last_guard_alert_fp = gcache.fingerprint(phrases, voice)

    def ensure_guard_alert_cache(self) -> bool:
        """Rebuild missing guard WAVs if phrases or system voice changed.

        Called on boot (via the wake-cache worker) and again just before
        guard engage so a settings edit is picked up before the first
        lock-on. Returns True if any synth ran, False if the bank was
        already current. Failures are swallowed by the caller.
        """
        from ..tts import guard_cache as gcache
        from ..tts.announce_policy import system_capability_announce_voice

        voice = system_capability_announce_voice()
        if not voice:
            return False
        phrases = gcache.cached_alert_phrases()
        fp = gcache.fingerprint(phrases, voice)
        last = getattr(self, "_last_guard_alert_fp", None)
        if last == fp and not gcache.missing_phrases(phrases, voice):
            return False
        if not gcache.phrases_changed(voice) and not gcache.missing_phrases(
                phrases, voice):
            self._last_guard_alert_fp = fp
            return False
        _orch().log.info("guard-cache: phrase bank or voice stale — ensuring %d line(s)",
                 len(phrases))
        self._prebuild_guard_alert_cache()
        return True

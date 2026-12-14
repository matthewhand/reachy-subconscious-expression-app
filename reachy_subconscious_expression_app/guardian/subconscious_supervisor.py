"""Subconscious supervisor, lifecycle loops, and conversation volume mixin for Guardian."""

from __future__ import annotations

import signal
import threading
import time


def _orch():
    from . import orchestrator
    return orchestrator


class _SubconsciousSupervisorMixin:
    """Subconscious supervision, inactivity/active-mode loops, chat volume, and cache rebuild."""

    def _spawn_subconscious(self) -> None:
        o = _orch()
        # M73: re-entrant lock — safe whether called bare (boot path in run())
        # or from wake() which already holds it. The is_alive() guard now runs
        # inside the lock so it can't race a concurrent _stop_subconscious()
        # nulling the thread between the check and the spawn.
        with self._lifecycle_lock:
            if self._subconscious_thread is not None and self._subconscious_thread.is_alive():
                o.log.warning("_spawn_subconscious: already running")
                return
            self._subconscious = o.SubconsciousService(
                queue=self.queue, state_machine=self.state, reachy=self._reachy,
                # M86.1 — let the subconscious stand its ambient motion (the M69
                # antenna-idle) down while guard mode owns the motors, so the
                # patrol thread is the sole driver. Read live each tick.
                suppress_ambient_fn=lambda: self._guard_suppress_ambient,
                # M86.2 — the STRONGER gate: pause ALL subconscious motor WRITES
                # (queued desires run TTS-only; no wake-up/energize on respawn)
                # so the patrol thread is the genuine sole motor driver. Read
                # LIVE (closes over self) so a subconscious (re)spawned by the
                # M77 supervisor WHILE guard is engaged comes up motor-paused —
                # exactly the live-observed respawn-mid-patrol case.
                motor_paused_fn=lambda: (
                    self._guard_motor_paused or self._look_at_busy
                    or self._antenna_indicator_busy or self._chat_track_busy
                ),
                # M24/bug1 — the ENTER-race handshake Event. The subconscious
                # SETs it around an in-flight non-tts_only motor write and CLEARs
                # it in a finally, so the patrol can bound-wait for an in-flight
                # play_move to finish before issuing its first motor command. The
                # SAME long-lived Event is shared across respawns (owned on
                # self), so the patrol always waits on the live writer.
                motor_busy_event=self._subconscious_motor_busy,
                # Issue #54 — Statue hold timeout + sticky e-stop.
                statue_idle_fn=self._statue_rest_eligible,
                estop_latched=self._motor_estop.is_set(),
                start_resting=self._take_boot_rest(),
                statue_torque_changed=self._record_statue_torque,
            )
            self._subconscious_thread = threading.Thread(
                target=self._subconscious.run, name="subconscious", daemon=True,
            )
            self._subconscious_thread.start()
            o.log.info("subconscious thread spawned")

    def _subconscious_supervisor_loop(self) -> None:
        """Respawn the subconscious thread if it dies while we're awake (M77)."""
        o = _orch()
        o.log.info("subconscious-supervisor started (interval=%.0fs)",
                   o.SUBCONSCIOUS_SUPERVISE_INTERVAL_S)
        while not self._stop.is_set():
            self._stop.wait(o.SUBCONSCIOUS_SUPERVISE_INTERVAL_S)
            if self._stop.is_set():
                return
            try:
                self._reconcile_guard_patrol_exit()
                self._reconcile_listening_gate()
                try:
                    self._reconcile_timed_sleep()
                    self._reconcile_scheduled_sleep_lock()
                except Exception:
                    o.log.debug("scheduled sleep-lock reconcile failed",
                                exc_info=True)
                if self.state.current == o.State.SLEEPING:
                    continue
                self._reconcile_wake_arm_for_conversation()
                try:
                    self._reconcile_wake_word_sleep_only()
                except Exception:
                    o.log.debug("wake-word sleep-only reconcile failed",
                                exc_info=True)
                with self._lifecycle_lock:
                    if self._stop.is_set() or self.state.current == o.State.SLEEPING:
                        continue
                    t = self._subconscious_thread
                    if t is not None and not t.is_alive():
                        o.log.warning(
                            "subconscious thread is dead while awake (state=%s) — "
                            "respawning", self.state.current.value)
                        self._spawn_subconscious()
            except Exception:
                o.log.exception(
                    "subconscious-supervisor tick raised; continuing (the "
                    "supervisor must outlive any single failure)")

    def _stop_subconscious(self) -> None:
        o = _orch()
        with self._lifecycle_lock:
            if self._subconscious is None:
                return
            o.log.info("stopping subconscious...")
            self._subconscious.stop()
            if self._subconscious_thread:
                self._subconscious_thread.join(timeout=o.DEFAULT_T_SHUTDOWN_S)
                if self._subconscious_thread.is_alive():
                    o.log.warning("subconscious thread did not exit within %ds", o.DEFAULT_T_SHUTDOWN_S)
            self._subconscious = None
            self._subconscious_thread = None
            o.log.info("subconscious stopped")

    def _inactivity_loop(self) -> None:
        """Inactivity timer: sleeps the system when no user activity has been seen for ``t_idle_sleep_s``."""
        o = _orch()
        o.log.info("inactivity-timer started (T_idle_sleep=%.0fs)", self._idle_sleep_s())
        while not self._stop.is_set():
            threshold = self._return_to_sleep_s()
            self._stop.wait(min(max(threshold / 5.0, 1.0), 15.0))
            if self._stop.is_set():
                return
            try:
                if self.state.current == o.State.SLEEPING:
                    continue
                if self._guard_mode_active:
                    self.touch_activity()
                    continue
                if self._turn_blocks_sleep():
                    continue
                reason = self._timeout_sleep_reason()
                if reason is None:
                    self._idle.reset()
                    continue
                if self._statue or reason == "no_person":
                    self._commit_timeout_sleep(reason)
                    continue
                self._idle_step(time.monotonic())
            except Exception:
                o.log.exception("inactivity-timer tick raised; continuing")

    @property
    def _idle_since(self) -> float | None:
        return self._idle.since

    @_idle_since.setter
    def _idle_since(self, value: float | None) -> None:
        self._idle.since = value

    @property
    def _idle_last_anim(self) -> float:
        return self._idle.last_anim

    @_idle_last_anim.setter
    def _idle_last_anim(self, value: float) -> None:
        self._idle.last_anim = value

    def _idle_step(self, now: float) -> str:
        """One idle-mode decision + action for the inactivity timer."""
        o = _orch()
        return self._idle.step(now, o.IdleActions(
            sleep=self._commit_timeout_sleep,
            touch=self.touch_activity,
            arm_wake_word=self._arm_wake_word,
            animate=self._play_idle_animation,
        ))

    def _play_idle_animation(self) -> None:
        """Enqueue one calm idle animation for the subconscious (motor owner)."""
        o = _orch()
        try:
            from ..expression.primitives import default_registry
            available = set(default_registry().all().keys())
        except Exception:
            o.log.debug("idle-mode registry read failed (non-fatal)", exc_info=True)
            return
        name = o.idle_mode.pick_idle_animation(available)
        if name is None:
            return
        try:
            self.queue.enqueue(o.MotionDesire(
                source="reaction", intent="calm", prosody="calm",
                intensity=0.3, duration_hint_s=1.0, interruptible=True,
                primitives=[name],
            ))
            o.log.info("idle-mode: enqueued idle animation %s", name)
        except Exception:
            o.log.debug("idle-mode enqueue failed (non-fatal)", exc_info=True)

    def _active_mode_loop(self) -> None:
        """Self-initiate a conversation on an ambient-noise breach, then exit if no person is seen."""
        o = _orch()
        from ..behaviours import active_mode
        o.log.info("active-mode loop started")
        while not self._stop.is_set():
            wait_s = 0.7 if (getattr(self, "_active", None) and self._active.active) else 2.0
            self._stop.wait(wait_s)
            if self._stop.is_set():
                return
            try:
                if not active_mode.enabled():
                    if self._active.active:
                        self._active.reset()
                        self._active_had_prelim = False
                        self._active_target_yaw = 0.0
                        self._active_target_pitch = 0.0
                    continue
                actions = self._active_actions()
                if self._active.active:
                    engaged_for = time.monotonic() - (self._active.engaged_since or 0.0)
                    if self._active_idle() and engaged_for > 5.0:
                        self._active.reset()
                        self._active_had_prelim = False
                        self._active_target_yaw = 0.0
                        self._active_target_pitch = 0.0
                    elif (time.monotonic() - self._active_last_presence) >= 1.0:
                        self._active_last_presence = time.monotonic()
                        res = self._active_grab_and_detect_person()
                        seen = bool(res and res.get("present"))
                        jpeg = res.get("jpeg") if isinstance(res, dict) else None
                        horiz_offset = res.get("center_offset") if isinstance(res, dict) else None
                        vert_offset = res.get("vertical_offset") if isinstance(res, dict) else None
                        self._active.on_presence_tick(seen, time.monotonic(),
                                                      actions=actions)
                        if seen:
                            try:
                                self._persist_from_res(res, jpeg)
                            except Exception:
                                o.log.debug("active persist failed (non-fatal)", exc_info=True)
                            self._handle_active_person_prelim_and_deep(jpeg)
                            self._active_track_to_center(horiz_offset, vert_offset)
                    continue
                cur = self._read_noise_class()
                if cur is not None:
                    action = self._active.on_noise_sample(
                        cur, time.monotonic(), idle=self._active_idle(),
                        actions=actions)
                    if action == "engage":
                        self._active_had_prelim = False
                        self._active_target_yaw = 0.0
                        self._active_target_pitch = 0.0
            except Exception:
                o.log.exception("active-mode loop tick raised; continuing")

    def _stop_conversation(self, *, reason: str = "") -> None:
        """Stop the conv loop and clear the activity heartbeat. Never raises."""
        o = _orch()
        try:
            from ..conversation import wake_preroll
            wake_preroll.cancel(reason or "conversation stopped")
        except Exception:
            o.log.warning("wake pre-roll cancel failed (reason=%s)", reason,
                          exc_info=True)
        try:
            from ..conversation import live_diarize
            live_diarize.close_from_guardian()
        except Exception:
            o.log.debug("live diarize close on stop failed (reason=%s)",
                        reason, exc_info=True)
        try:
            from ..conversation import pipecat_client
            pipecat_client.close_from_guardian()
        except Exception:
            o.log.debug("pipecat close on stop failed (reason=%s)",
                        reason, exc_info=True)
        try:
            self.conscious.stop()
        except Exception:
            o.log.exception("conscious.stop failed (reason=%s)", reason)
        try:
            from ..tts.audio_sink import _flush_media_player
            if getattr(self, "_reachy", None) is not None and not getattr(self.conscious, "owns_audio", False):
                _flush_media_player(self._reachy)
        except Exception:
            o.log.debug("media flush on hang-up failed (reason=%s)", reason,
                        exc_info=True)
        self._chat_volume_restore(reason)
        try:
            from ..conscious.conv_activity import clear_conversation_activity
            clear_conversation_activity()
        except Exception:
            o.log.debug("clear_conversation_activity failed (reason=%s)",
                        reason, exc_info=True)
        try:
            from ..core.ephemeral_paths import path_for
            p = path_for("conv_alive")
            if p.exists():
                p.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            from ..behaviours import listening
            listening.restore_after_conversation()
        except Exception:
            o.log.debug("listening restore after conversation failed (reason=%s)",
                        reason, exc_info=True)

    CHAT_LIVE_TIMEOUT_S = 30.0
    CHAT_VOLUME_REASSERT_S = 5.0

    def _chat_volume_up(self, reason: str = "") -> None:
        """Chat entry: remember pre-chat level and raise speaker to preferred/night-capped level."""
        o = _orch()
        if o._guardian_asleep(self):
            o.log.info("volume: chat entry ignored while SLEEPING (reason=%s)", reason)
            return
        amp_restore = getattr(self, "_amp_restore", None)
        if amp_restore is not None:
            amp_restore(f"chat:{reason}")
        try:
            self._volume_fade_cancel.set()
            if self._pre_chat_volume is None:
                cur = self._volume.current_percent()
                self._pre_chat_volume = int(cur) if cur is not None else -1
            self._chat_volume_gen += 1
            gen = self._chat_volume_gen
            from ..audio.volume import set_chat_user_muted
            set_chat_user_muted(False)
            self._volume.restore_full()
            o.log.info("volume: chat entry -> preferred/night-capped (reason=%s, was %s)",
                       reason, self._pre_chat_volume)
        except Exception:
            o.log.debug("chat volume up failed (non-fatal)", exc_info=True)
            return
        if self.CHAT_VOLUME_REASSERT_S <= 0 and self.CHAT_LIVE_TIMEOUT_S <= 0:
            return
        started_at = time.time()
        threading.Thread(
            target=self._chat_volume_reassert, args=(started_at, gen),
            name="guardian-chat-volume", daemon=True,
        ).start()

    def _chat_volume_reassert(self, started_at: float, gen: int = 0) -> None:
        """Keep the speaker at the preferred (night-capped) level for the chat."""
        o = _orch()
        from ..agents import completion_handler as ch
        from ..audio.volume import chat_user_muted, raise_target_percent
        live_deadline = time.monotonic() + max(0.0, self.CHAT_LIVE_TIMEOUT_S)
        saw_live = self.CHAT_LIVE_TIMEOUT_S <= 0
        while (
            not self._stop.is_set()
            and self._chat_active()
            and gen == self._chat_volume_gen
            and not o._guardian_asleep(self)
        ):
            if not saw_live:
                try:
                    saw_live = ch.CONV_ALIVE_FILE.stat().st_mtime >= started_at - 1.0
                except OSError:
                    saw_live = False
                if not saw_live and time.monotonic() < live_deadline:
                    self._stop.wait(0.5)
                    continue
                saw_live = True
            try:
                if chat_user_muted():
                    pass
                elif not self._chat_active() or gen != self._chat_volume_gen:
                    return
                else:
                    cur = self._volume.current_percent()
                    target = raise_target_percent()
                    if cur is None or cur < target:
                        if (
                            not self._chat_active()
                            or gen != self._chat_volume_gen
                            or chat_user_muted()
                        ):
                            return
                        self._volume.set_percent(target)
                        o.log.info(
                            "volume: chat live -> re-asserted %d%% (was %s)",
                            target, cur,
                        )
            except Exception:
                o.log.debug("chat volume re-assert failed", exc_info=True)
            if self.CHAT_VOLUME_REASSERT_S <= 0:
                return
            self._stop.wait(self.CHAT_VOLUME_REASSERT_S)

    def _chat_volume_restore(self, reason: str = "") -> None:
        """Chat end: restore the pre-chat speaker level. Never raises."""
        o = _orch()
        self._chat_volume_gen += 1
        from ..audio.volume import set_chat_user_muted
        set_chat_user_muted(False)
        prev, self._pre_chat_volume = self._pre_chat_volume, None
        if prev is None or prev < 0 or prev >= 100:
            return
        try:
            self._volume.set_percent(prev)
            o.log.info("volume: chat ended -> restored pre-chat %d%% (reason=%s)",
                       prev, reason)
        except Exception:
            o.log.debug("chat volume restore failed (non-fatal)", exc_info=True)

    _watchdog_loop = _inactivity_loop

    def _agent_run_watcher_loop(self) -> None:
        """M84 — poll pending_agent_runs.json and deliver results as notifications."""
        o = _orch()
        POLL_S = 15.0
        while not self._stop.is_set():
            self._stop.wait(POLL_S)
            if self._stop.is_set():
                break
            try:
                self._agent_run_watcher_tick()
            except Exception:
                o.log.exception("agent-run-watcher: tick failed")

    def _agent_run_watcher_tick(self) -> None:
        """Single iteration of the run-watcher — split out for testability."""
        import json
        import urllib.request
        from ..agents import pending_runs
        from ..agents.hermes import hermes_url, hermes_key
        from ..notifications.models import NotificationRequest
        from ..notifications.nqueue import default_queue

        o = _orch()
        runs = pending_runs.read_all()
        if not runs:
            return

        url_base = hermes_url()
        if not url_base:
            return

        headers = {"Accept": "application/json"}
        key = hermes_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"

        for run in runs:
            run_id = run.get("run_id")
            if not run_id:
                continue
            try:
                req = urllib.request.Request(
                    f"{url_base}/v1/runs/{run_id}", headers=headers)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    final = json.loads(resp.read())
            except Exception:
                o.log.warning("agent-run-watcher: final() failed for %s",
                              run_id, exc_info=True)
                continue

            status = final.get("status") or "unknown"
            if status not in ("completed", "failed", "cancelled"):
                o.log.debug("agent-run-watcher: run %s still %s", run_id, status)
                continue

            task_label = run.get("task_summary", "your task")[:80]
            output = (final.get("output") or "").strip()

            if status == "completed" and output:
                message = f"Agent result for '{task_label}': {output}"
                urgency = "high"
            else:
                err = final.get("error") or "no output returned"
                message = f"Agent task '{task_label}' {status}: {err}"
                urgency = "medium"

            try:
                default_queue().enqueue(
                    NotificationRequest(
                        message=message,
                        title="Agent task complete",
                        source="hermes",
                        urgency=urgency,
                    ),
                    source="hermes",
                )
                o.log.info("agent-run-watcher: run %s %s → notification queued",
                           run_id, status)
            except Exception:
                o.log.warning("agent-run-watcher: enqueue failed for %s",
                              run_id, exc_info=True)

            pending_runs.remove(run_id)

    def terminate_conv(self, reason: str = "manual") -> bool:
        """M59.5 — kill the conversation process, then re-arm/normalize lifecycle state."""
        o = _orch()
        o.log.warning("terminate_conv verb (reason=%s)", reason)
        self._stop_conversation(reason=f"terminate_conv:{reason}")
        pid = o.live_contracts.read_conv_pid()
        if pid is None:
            o.log.warning("terminate_conv: no conv PID on file; nothing to kill")
        else:
            try:
                o.os.kill(pid, signal.SIGTERM)
                o.log.warning("terminate_conv: sent SIGTERM to conv pid=%d", pid)
            except ProcessLookupError:
                o.log.info("terminate_conv: conv pid=%d already gone", pid)
            except Exception:
                o.log.exception("terminate_conv: os.kill(%s) failed", pid)
        if self.state.current == o.State.SLEEPING:
            self._arm_wake_word()
        else:
            self._disarm_wake_word()
        try:
            cur = self.state.current
            if cur == o.State.SLEEPING:
                pass
            elif cur != o.State.IDLE:
                self.state.transition(o.State.IDLE, reason=f"terminate_conv:{reason}")
        except Exception:
            o.log.exception("terminate_conv: state normalise failed")
        if self._wait_in_statue and self._statue_wait_allowed():
            self._enter_statue(f"hang-up:{reason}")
        self._publish_state()
        self._record_mode("chat_end")
        return True

    def _schedule_wake_ack_retry(self) -> None:
        """Retry network wake-ack synth in the background (issue #159)."""
        n = int(getattr(self, "_wake_ack_network_retries", 0) or 0)
        if n >= 3:
            return
        if getattr(self, "_wake_ack_retry_pending", False):
            self._wake_ack_retry_queued = True
            return
        self._wake_ack_retry_pending = True
        self._wake_ack_retry_queued = False
        self._wake_ack_network_retries = n + 1
        threading.Thread(
            target=self._retry_wake_ack_network,
            name="guardian-wake-ack-retry",
            daemon=True,
        ).start()

    def _retry_wake_ack_network(self) -> None:
        o = _orch()
        try:
            time.sleep(2.0)
            self._prebuild_wake_cache_worker()
        except Exception:
            o.log.debug("wake-ack network retry failed", exc_info=True)
        finally:
            self._wake_ack_retry_pending = False
            if getattr(self, "_wake_ack_retry_queued", False):
                self._wake_ack_retry_queued = False
                self._schedule_wake_ack_retry()

    def _on_persona_changed(self, new_persona) -> None:
        """personas.on_persona_changed callback. Re-uses the lazy path."""
        o = _orch()
        try:
            self.maybe_resynth_wake_cache()
        except Exception:
            o.log.exception("_on_persona_changed: re-synth dispatch failed")

    def maybe_resynth_wake_cache(self) -> bool:
        """Re-synth the wake cache if TTS model, seed, or voice changed."""
        o = _orch()
        try:
            fp = o._wake_cache.ack_config_fingerprint()
            voice = fp
            try:
                voice = o.current_persona().voice
            except Exception:
                pass
        except Exception:
            o.log.debug("maybe_resynth_wake_cache: fingerprint failed", exc_info=True)
            return False
        last = getattr(self, "_last_prebuilt_fp", None)
        if last is None:
            last = getattr(self, "_last_prebuilt_voice", None)
            if last is not None and last == voice:
                return False
        if last == fp:
            return False
        o.log.info(
            "wake-cache: ack config changed (%s -> %s); clearing + re-synth",
            last, fp,
        )
        try:
            o._wake_cache.clear_cache()
        except Exception:
            o.log.exception("wake-cache clear failed; continuing with rebuild anyway")
        self._last_prebuilt_fp = fp
        self._last_prebuilt_voice = voice
        threading.Thread(
            target=self._prebuild_wake_cache_worker,
            name="guardian-wake-rebuild",
            daemon=True,
        ).start()
        return True

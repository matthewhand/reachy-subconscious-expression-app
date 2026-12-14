"""Sleep-lock, timeout sleep, noise-to-statue, amp fade, antenna indicator, and boot statue mixin."""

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


class _SleepNoiseMixin:
    # ---- sleep lock (docs/SLEEP_LOCK.md) ------------------------------------

    def _sleep_locked(self) -> bool:
        """True iff SLEEPING and the persistent sleep lock is in force.

        While locked only a deliberate wake (``wake`` verb / WebUI Wake /
        ``POST /wake``, WebUI enter-guard, forced ``simulate_wake``, or
        ``sleep_unlock``) may leave Sleep; wake-words, waves and in-process
        schedulers are logged and ignored. Best-effort: any error reads as
        unlocked so a filesystem hiccup can never wedge a wake.
        """
        try:
            return (self.state.current == State.SLEEPING
                    and _orch().sleep_lock.is_locked())
        except Exception:
            _orch().log.debug("sleep-lock probe failed (non-fatal)", exc_info=True)
            return False

    def _note_sleep_lock_block(self, trigger: str, *,
                               throttle_s: float = 0.0) -> None:
        """Log one 'ignored while sleep-locked' line (optionally throttled
        per trigger so the 1 s reconcile paths stay quiet)."""
        now = _orch().time.monotonic()
        key = trigger.split(" ", 1)[0]
        last = self._sleep_lock_notes.get(key)
        if throttle_s > 0 and last is not None and now - last < throttle_s:
            return
        self._sleep_lock_notes[key] = now
        _orch().log.info("sleep lock: ignoring %s — staying asleep (deliberate wake "
                 "required: WebUI Wake / POST /wake / sleep_unlock verb)",
                 trigger)

    def _set_sleep_lock(self, reason: str) -> None:
        """Set the lock for a sleep with ``reason`` when knob + scope allow."""
        try:
            if _orch().sleep_lock.should_lock_for(reason):
                _orch().sleep_lock.lock(reason=reason)
        except Exception:
            _orch().log.debug("sleep-lock set failed (non-fatal)", exc_info=True)

    def _clear_sleep_lock(self, reason: str) -> bool:
        """Deliberate wake / unlock: clear the lock. Returns True iff a lock
        was removed (callers republish state + re-arm when still asleep)."""
        try:
            regular = _orch().sleep_lock.unlock(reason=reason)
            timed = _orch().timed_sleep.clear()
            return bool(regular or timed)
        except Exception:
            _orch().log.debug("sleep-lock clear failed (non-fatal)", exc_info=True)
            return False

    def _sleep_unlock(self, reason: str = "request") -> None:
        """``sleep_unlock`` verb: clear the lock but STAY asleep, so the
        wake-word (and other triggers) work again. Re-arms the detectors if
        the pause-listener knob had paused them."""
        with self._lifecycle_lock:
            try:
                from ..audio import night_volume
                night_volume.note_held_wake_if_night()
            except Exception:
                _orch().log.debug("note_held_wake on sleep_unlock failed",
                          exc_info=True)
            removed = self._clear_sleep_lock(f"sleep_unlock:{reason}")
            _orch().log.info("sleep_unlock verb: lock %s; state=%s (staying put)",
                     "cleared" if removed else "was not set",
                     self.state.current.value)
            if self.state.current == State.SLEEPING:
                self._arm_wake_word()
            self._publish_state()

    def _reconcile_scheduled_sleep_lock(self) -> None:
        """``scheduled`` scope: release the lock once the quiet window ends.

        The lock is presence-based and set by a sleep INSIDE the schedule
        window, so without this a night sleep would stay deaf all morning —
        the same trap issue #59 fought (and the "deaf for weeks" live bug).
        No-op unless locked, and never releases an ``all`` / ``explicit``
        scope lock (those are deliberate and only a wake/unlock clears them).
        Cheap: an env read + a stat per tick. Best-effort; never raises into
        the supervisor loop.
        """
        if self._stop.is_set() or not _orch().sleep_lock.is_regular_locked():
            return
        with self._lifecycle_lock:
            if (_orch().sleep_lock.scope() != _orch().sleep_lock.SCOPE_SCHEDULED
                    or _orch().sleep_lock.scheduler_locks()
                    or not _orch().sleep_lock.unlock("schedule:window-ended")):
                return
            if self.state.current == State.SLEEPING:
                self._arm_wake_word()
                self._publish_state()

    def _preserve_quiet_sleep_lock(self) -> bool:
        """Apply the quiet lock before releasing a timed lease in its window."""
        from ..audio import night_volume
        return (self.state.current != State.SLEEPING
                or _orch().sleep_lock.is_regular_locked()
                or _orch().sleep_lock.scope() != _orch().sleep_lock.SCOPE_SCHEDULED
                or not night_volume.should_sleep_locked_now()
                or _orch().sleep_lock.lock("schedule:timed-sleep-expired"))

    def _reconcile_timed_sleep(self) -> None:
        if self._stop.is_set() or not _orch().sleep_lock.enabled() or not _orch().timed_sleep.is_armed():
            return
        with self._lifecycle_lock:
            if _orch().timed_sleep.reconcile(self._preserve_quiet_sleep_lock):
                if self.state.current == State.SLEEPING:
                    self._arm_wake_word()
                self._publish_state()

    def _sleep_for(self, seconds: int) -> bool:
        with self._lifecycle_lock:
            if not _orch().sleep_lock.enabled() or not _orch().timed_sleep.arm(seconds):
                return False
            # Persist before teardown so a crash during sleep still boots safe.
            # Drop the timer on a handled failure that leaves the guardian awake.
            try:
                if not self.sleep(reason="request:timed", lock=False):
                    return False
                self._arm_wake_word()
                self._publish_state()
                return True
            finally:
                if self.state.current != State.SLEEPING:
                    _orch().timed_sleep.clear()

    def _idle_sleep_s(self) -> float:
        """Idle seconds before auto-Sleep: the voice-settable user setting
        (issue #65) wins over the constructor / env default."""
        try:
            from ..core import user_settings
            v = user_settings.get("idle_sleep_s")
            if v is not None:
                return float(v)
        except Exception:
            _orch().log.debug("idle_sleep_s user setting read failed", exc_info=True)
        return float(self.t_idle_sleep_s)

    @property
    def wake_origin(self) -> str | None:
        return self._wake_origin

    def _record_wake_origin(self, reason: str, *,
                            deliberate: bool = False) -> None:
        """Stamp how we left SLEEPING and start the return-to-sleep clock."""
        self._wake_origin = _orch().classify_wake_origin(reason, deliberate=deliberate)
        self._wake_return_upgraded = False
        self._last_person_seen_mono = None
        self._vision_watch_start = None
        self._vision_tick_mono = None
        try:
            self.touch_activity()
        except Exception:
            _orch().log.debug("touch_activity on wake origin failed", exc_info=True)

    def _noise_wake_return_s(self) -> float:
        try:
            from ..core import user_settings
            v = user_settings.get("noise_wake_return_s")
            if v is not None:
                return float(v)
        except Exception:
            _orch().log.debug("noise_wake_return_s user setting read failed",
                      exc_info=True)
        return float(_orch().DEFAULT_NOISE_WAKE_RETURN_S)

    def _return_to_sleep_s(self) -> float:
        """Seconds of no real engagement before a silent return-to-sleep."""
        if (self._wake_origin == _orch().WAKE_ORIGIN_NOISE
                and not self._wake_return_upgraded):
            return self._noise_wake_return_s()
        return self._idle_sleep_s()

    def _no_person_aggressive_s(self) -> float:
        try:
            from ..core import user_settings
            v = user_settings.get("no_person_aggressive_s")
            if v is not None:
                return float(v)
        except Exception:
            _orch().log.debug("no_person_aggressive_s user setting read failed",
                      exc_info=True)
        return float(_orch().DEFAULT_NOISE_PERSON_AGGRESSIVE_S)

    @property
    def last_person_seen(self) -> float | None:
        """Monotonic timestamp of the last face/person, or None."""
        return self._last_person_seen_mono

    def note_person(self, seen: bool, *, vision_ok: bool = True,
                    now: float | None = None) -> None:
        """Record a vision tick: person present/absent, or camera/estimator fail."""
        now = _orch().time.monotonic() if now is None else float(now)
        self._vision_tick_mono = now
        if not vision_ok:
            self._vision_ok = False
            if not self._vision_error_logged:
                self._vision_error_logged = True
                _orch().log.info("no-person: vision unavailable — keeping origin-based timer")
            return
        self._vision_ok = True
        self._vision_error_logged = False
        if self._vision_watch_start is None:
            self._vision_watch_start = now
        if seen:
            self._last_person_seen_mono = now

    def _vision_fresh(self, now: float | None = None) -> bool:
        """True only if a camera/pose tick landed within VISION_STALE_S."""
        if not getattr(self, "_vision_ok", False):
            return False
        tick = getattr(self, "_vision_tick_mono", None)
        if tick is None:
            return False
        now = _orch().time.monotonic() if now is None else float(now)
        return (now - tick) <= float(self.VISION_STALE_S)

    def person_absent_s(self, now: float | None = None) -> float | None:
        """Seconds since the last person, or since watch start if never seen.

        None when vision is unavailable/errored, stale, or has never produced a tick.
        """
        now = _orch().time.monotonic() if now is None else float(now)
        if not self._vision_fresh(now):
            return None
        if self._last_person_seen_mono is not None:
            return max(0.0, now - self._last_person_seen_mono)
        if self._vision_watch_start is not None:
            return max(0.0, now - self._vision_watch_start)
        return None

    def _reply_in_flight(self) -> bool:
        """TTS/playback or a CPU-budgeted turn — not merely LISTENING."""
        try:
            from ..core import barge_signal
            if barge_signal.reply_playback_active():
                return True
            if barge_signal.own_speech_playing():
                return True
        except Exception:
            pass
        try:
            from ..core import cpu_budget
            if cpu_budget.busy():
                return True
        except Exception:
            pass
        return False

    def _turn_blocks_sleep(self) -> bool:
        """Block sleep only while a reply or turn is actually in flight.

        An abandoned wake-word chat (thread alive, nobody talking) must still
        time out on the idle clock. A fresh conversation heartbeat is the
        post-chat grace so we do not sleep the instant a turn ends.
        """
        if self._reply_in_flight():
            return True
        try:
            from ..conscious.conv_activity import conversation_activity_age_s
            if conversation_activity_age_s() < 15.0:
                return True
        except Exception:
            pass
        return False

    def _timeout_sleep_reason(self, age: float | None = None,
                              absent: float | None = False) -> str | None:
        """Which return-to-sleep rule fires, or None to keep waiting.

        ``absent is False`` (the default) means read :meth:`person_absent_s`.
        Pass ``None`` to simulate a vision error / never-seen tick.
        Activity-age read failures propagate so the inactivity loop can retry
        without treating them as infinite idle.
        """
        if self._turn_blocks_sleep():
            return None
        if age is None:
            age = float(self.last_user_event_age())
        if absent is False:
            try:
                absent = self.person_absent_s()
            except Exception:
                absent = None
            vision_ok = absent is not None
        else:
            vision_ok = absent is not None
        hold = self._no_person_aggressive_s()
        if vision_ok and absent is not None and float(absent) >= hold:
            idle = min(float(age), float(absent) - hold)
            if idle >= self._noise_wake_return_s():
                return "no_person"
            return None
        limit = self._return_to_sleep_s()
        if float(age) > limit:
            return "return-to-sleep"
        return None

    def note_engagement(self, kind: str = "chat") -> None:
        """A non-noise transcript, chat turn, or wake word: reset the clock
        and, after a noise wake, upgrade to the longer idle window."""
        try:
            self.touch_activity()
        except Exception:
            _orch().log.debug("note_engagement touch failed", exc_info=True)
        if (kind or "").strip().lower() in _orch()._ENGAGE_KINDS:
            if self._wake_origin == _orch().WAKE_ORIGIN_NOISE:
                self._wake_return_upgraded = True

    def _commit_timeout_sleep(self, reason: str = "return-to-sleep") -> object:
        """Unlocked silent sleep from the inactivity timer. Logs origin + idle."""
        try:
            idle_s = float(self.last_user_event_age())
        except Exception:
            idle_s = float("nan")
        try:
            absent = self.person_absent_s()
        except Exception:
            absent = None
        if reason == "no_person":
            _orch().log.info("return-to-sleep: origin=%s reason=no_person absent=%s",
                     self._wake_origin or "unknown",
                     "n/a" if absent is None else f"{absent:.1f}")
        else:
            _orch().log.info("return-to-sleep: origin=%s idle=%.1fs reason=%s",
                     self._wake_origin or "unknown", idle_s, reason)
        try:
            return self.sleep(reason=reason, lock=None)
        except TypeError:
            try:
                return self.sleep(reason=reason)
            except TypeError:
                return self.sleep(reason)

    # ---- voice release of a locked sleep (issue #62) ------------------------

    def _begin_voice_release(self, model_name: str) -> None:
        """Locked + wake word: open ONE short in-memory listen window."""
        try:
            if not _orch()._voice_release.enabled() or self._release_busy.is_set():
                return
            lst = self._listener
            if lst is None or not hasattr(lst, "frame_tap"):
                return
            self._release_busy.set()
            win = _orch()._voice_release.ReleaseWindow()
            lst.frame_tap = win.push
            _orch().threading.Thread(target=self._voice_release_worker,
                             args=(win, lst, model_name),
                             name="voice-release", daemon=True).start()
            _orch().log.info("voice release: listening for 'unlock sleep' / 'wake up "
                     "for real' (window <= %.0fs, in memory only)", win.max_s)
        except Exception:
            self._release_busy.clear()
            _orch().log.debug("voice release start failed (non-fatal)", exc_info=True)

    def _transcribe_release(self, pcm: bytes) -> str | None:
        """On-board STT of the held window (injectable in tests)."""
        from ..conversation import onboard_stt
        return onboard_stt.shared().transcribe_pcm16(pcm, 16000)

    def _voice_release_worker(self, win, lst, model_name: str) -> None:
        action = None
        try:
            win.wait()
        finally:
            try:
                lst.frame_tap = None
            except Exception:
                pass
            win.close()
        try:
            if win.speech_seen and not self._stop.is_set():
                pcm = win.take_audio()
                try:
                    text = self._transcribe_release(pcm)
                finally:
                    del pcm                       # never kept, never written
                action = _orch()._voice_release.classify(text)
            _orch().log.info("voice release: decision=%s", action or "no match")
            if action is None or not self._sleep_locked():
                return
            if action == _orch()._voice_release.ACTION_UNLOCK:
                self._sleep_unlock(reason="voice")
            elif action == _orch()._voice_release.ACTION_WAKE:
                self.wake(reason="voice-release", start_conversation=True,
                          deliberate=True)
        except Exception:
            _orch().log.warning("voice release failed (non-fatal)", exc_info=True)
        finally:
            self._release_busy.clear()

    # ---- noise-to-Statue (issue #63) -----------------------------------------

    def _attach_listener_taps(self) -> None:
        lst = self._listener
        if lst is not None:
            try:
                lst.noise_tap = self._on_noise_sample
            except Exception:
                _orch().log.debug("attach noise tap failed (non-fatal)", exc_info=True)

    def _noise_wake_blocked(self) -> bool:
        """Cheap gate, safe on the audio thread: noise only counts for an
        unlocked, un-e-stopped, un-guarded SLEEPING Reachy."""
        return (self.state.current != State.SLEEPING
                or self._guard_mode_active
                or self._motor_estop.is_set()
                or self._noise_busy.is_set()
                or not _orch()._noise_wake.user_enabled()
                or self._sleep_locked()
                # Issue #259: Reachy's own voice (e.g. a spoken status
                # announcement while asleep) is not noise.
                or _orch()._noise_wake.own_speech_active())

    def _on_noise_sample(self, rms: float) -> None:
        """One mic-block RMS from the wake-word listener's audio thread."""
        try:
            if self._noise_wake_blocked():
                if self._noise_policy._above_since is not None:
                    self._noise_policy.reset()
                return
            asleep_for = _orch().time.monotonic() - self._sleep_since_mono
            if self._noise_policy.feed(rms, asleep_for_s=asleep_for):
                self._noise_busy.set()
                _orch().threading.Thread(target=self._noise_wake_worker,
                                 args=("noise",), name="noise-to-statue",
                                 daemon=True).start()
        except Exception:
            _orch().log.debug("noise sample failed (non-fatal)", exc_info=True)

    def _noise_wake_worker(self, reason: str) -> None:
        try:
            self.noise_to_statue(reason)
        except Exception:
            _orch().log.warning("noise-to-statue failed (non-fatal)", exc_info=True)
        finally:
            self._noise_busy.clear()

    def noise_to_statue(self, reason: str = "noise") -> bool:
        """SLEEPING (unlocked) -> Statue rest: peek pose, then motors off.

        No chat, no greeting, no volume restore. The wake word / a wave
        stands it up. Issue #89: briefly torque on to ease a side-tilted
        peek so the camera clears the torso shroud after gravity sag;
        Sleep's own full rest is unchanged.
        """
        with self._lifecycle_lock:
            if (self.state.current != State.SLEEPING or self._sleep_locked()
                    or self._motor_estop.is_set() or self._guard_mode_active):
                return False
            _orch().log.info("noise-to-statue: sustained noise (threshold %.3f) — "
                     "Sleep -> Statue rest (peek then motors off), no chat",
                     self._noise_policy.last_threshold)
            self._clear_sleep_sensitivity()
            if not self.state.transition(State.IDLE,
                                         reason=f"noise:{reason}"):
                return False
            # Start the return-to-sleep clock now, not after the peek: the
            # inactivity loop can tick while the peek eases and would read
            # the stale pre-sleep stamp (idle=hours) and sleep at once.
            self._record_wake_origin(f"noise:{reason}")
            # Resting start: the subconscious must not enable/wake_up. Make
            # sure torque really is off first, then the peek briefly
            # enables, eases, and disables again.
            if self._daemon_motor_mode() != _orch().daemon_motors.MODE_DISABLED:
                self._ensure_torque_off("noise-to-statue", animate=False)
            if not self._apply_statue_peek():
                return False
            self._boot_rest_pending = True
            self._spawn_subconscious()
            self._wait_in_statue = True
            trigger = "noise" if reason == "noise" else "request"
            self._enter_statue(trigger, resting=True)
            if trigger == "noise":
                _orch().mode_history.wake("noise")
            return True

    def request_statue_rest(self, reason: str = "request") -> tuple[bool, str]:
        """On-request motors-off Statue: Sleep (unlocked full rest) -> Statue.

        Reuses :meth:`noise_to_statue` for the Sleep -> Statue hop (including
        the peek). Refused with a clear reason under sleep lock or e-stop.
        Existing motors-on ``wake:statue`` is a different path.
        """
        if _orch().sleep_lock.is_locked():
            _orch().log.info("statue_rest refused: sleep lock is set (%s)", reason)
            return False, "sleep lock is set"
        if self._motor_estop.is_set() or _orch().estop_latch.is_latched():
            _orch().log.info("statue_rest refused: e-stop is set (%s)", reason)
            return False, "e-stop is set"
        if self._guard_mode_active:
            _orch().log.info("statue_rest refused: guard mode is active (%s)", reason)
            return False, "guard mode is active"
        if self.state.current != State.SLEEPING:
            if not self.sleep(reason=f"statue_rest:{reason}", lock=False):
                return False, "could not rest"
        if _orch().sleep_lock.is_locked():
            return False, "sleep lock is set"
        if self._motor_estop.is_set() or _orch().estop_latch.is_latched():
            return False, "e-stop is set"
        if not self.noise_to_statue(reason):
            if self._motor_estop.is_set() or _orch().estop_latch.is_latched():
                return False, "e-stop is set"
            if _orch().sleep_lock.is_locked():
                return False, "sleep lock is set"
            return False, "could not enter statue rest"
        return True, "ok"

    def _statue_peek_blocked(self) -> bool:
        return (self._motor_estop.is_set() or _orch().estop_latch.is_latched()
                or _orch().sleep_lock.is_locked())

    def _apply_statue_peek(self) -> bool:
        """Ease the sneaky-peek pose, then drop torque. False if blocked."""
        if self._statue_peek_blocked():
            return False
        from . import statue_peek
        pose = statue_peek.peek_pose()
        _orch().log.info("statue peek: yaw=%.1f pitch=%.1f roll=%.1f ease=%.2fs "
                 "hold=%.2fs (create_head_pose deg; neg pitch = look up)",
                 pose.yaw_deg, pose.pitch_deg, pose.roll_deg,
                 pose.ease_s, pose.hold_s)
        ok = statue_peek.apply_peek(
            self._reachy, blocked_fn=self._statue_peek_blocked)
        self._record_peek_view()
        # Issue #93 — peek changes the view; wait, then hard re-seed
        # stage 1 from the parked frame (do not EMA the peek-time bg).
        self._wave_on_view_change(settle=True)
        if not ok:
            _orch().log.info("statue peek: aborted (sleep lock or e-stop)")
        return ok

    def _record_peek_view(self) -> None:
        """In-memory frame → metrics-only occlusion log. Never writes images."""
        try:
            from . import statue_peek
            frame = None
            reachy = self._reachy
            media = getattr(reachy, "media", None) if reachy is not None else None
            if media is not None:
                try:
                    frame = media.get_frame()
                except Exception:
                    frame = None
            report = statue_peek.analyze_peek_view(frame)
            statue_peek.write_peek_view(report)
            _orch().log.info("statue peek view: occluded=%s bottom_uniformity=%s",
                     report.get("occluded"), report.get("bottom_uniformity"))
        except Exception:
            _orch().log.debug("statue peek view check failed (non-fatal)",
                      exc_info=True)

    def _amp_remember(self) -> None:
        """Sleep: note the amp (``PCM,1``) level BEFORE the fade moves it."""
        try:
            self._amp.remember()
        except Exception:
            _orch().log.debug("sleep amp remember failed (non-fatal)", exc_info=True)

    def _fade_to_silence_then_mute_amp(self) -> None:
        """Fade-thread body: the (#53 dual-PCM) fade to 0%, then — unless a
        wake cancelled it — drop + MUTE the amp control. Done after the fade
        because each fade step re-``unmute``s both PCM indices."""
        self._volume.fade_to_silence(cancel_fn=self._volume_fade_cancel.is_set)
        if (not self._volume_fade_cancel.is_set()
                and self.state.current == State.SLEEPING):
            self._amp_down_for_sleep()

    def _amp_down_for_sleep(self) -> None:
        """Sleep: drop the speaker amp (``PCM,1``). Best-effort."""
        try:
            self._amp.down_for_sleep()
        except Exception:
            _orch().log.debug("sleep amp down failed (non-fatal)", exc_info=True)

    def _amp_restore(self, reason: str) -> None:
        """Genuine wake / chat entry: restore the speaker amp — but never
        while the sleep lock holds (nothing may raise it while asleep)."""
        if self._sleep_locked():
            _orch().log.info("sleep amp: restore refused while sleep-locked (%s)", reason)
            return
        try:
            self._amp.restore()
        except Exception:
            _orch().log.debug("sleep amp restore failed (non-fatal)", exc_info=True)

    def _wake_hard_locked(self) -> bool:
        """M91 — True iff a wake is HARD-locked out right now by the M89 curve.

        Asks the listener whether it is inside the sleep hard-lockout window
        (the ~10 s shut-out after sleep where the audio path drops every real
        detection). Used to keep the WebUI ``simulate_wake`` verb faithful: a
        sim wake bypasses the audio loop, so without this it could wake the
        robot during a window a real audio wake can't cross.

        Best-effort by design — a missing listener (tests / pre-run()), a
        listener without the method, or any error all read as "not locked" so
        the sim button is never wedged. Mirrors the permissive failure mode of
        the other listener wrappers above.
        """
        if self._listener is None:
            return False
        try:
            return bool(self._listener.is_wake_locked())
        except Exception:
            _orch().log.debug("wake-lock probe failed (non-fatal); treating as unlocked",
                      exc_info=True)
            return False

    def _start_volume_fade_to_silence(self) -> None:
        """Kick off a background fade of the ALSA volume down to silence (sleep).

        Spawns a DAEMON thread running ``volume.fade_to_silence`` so the ~10 s
        fade does NOT delay the sleep transition. The fade is cancellable: it
        polls ``self._volume_fade_cancel.is_set`` before every step, so a genuine
        wake (which sets that Event) stops the dive promptly. We clear the Event
        first so a fade started after a prior wake isn't instantly cancelled, and
        we don't start a second fade if one is still running.

        Best-effort: thread-spawn / amixer failures are swallowed — a volume
        hiccup must never break the sleep path. No robot connection is touched
        (PCM is a system mixer).
        """
        try:
            t = self._volume_fade_thread
            if t is not None and t.is_alive():
                # A fade is already in flight (e.g. rapid re-sleep); let it run.
                _orch().log.debug("volume fade already running — not starting another")
                return
            # Clear any stale cancel from a previous wake so this fade can run.
            self._volume_fade_cancel.clear()
            t = _orch().threading.Thread(
                target=self._fade_to_silence_then_mute_amp,
                name="guardian-volume-fade",
                daemon=True,
            )
            self._volume_fade_thread = t
            t.start()
            _orch().log.info("volume: fading to silence on sleep (background)")
        except Exception:
            _orch().log.debug("starting volume fade failed (non-fatal)", exc_info=True)

    def _restore_volume_on_wake(self, *, force: bool = False) -> None:
        """Cancel any in-flight sleep fade and snap the volume back to full (wake).

        Sets the cancel Event so a still-running ``fade_to_silence`` stops at its
        next step, then calls ``volume.restore_full()`` (preferred level,
        capped at the night volume_pct inside quiet hours) so the wake
        greeting is audible. MUST be called BEFORE the greeting is enqueued.

        Exception: when Animation audio master is **completely silent** (sidecars
        off + operator-latched volume 0), keep the speaker at 0% so wake does not
        undo the belt-and-braces mute. Operator re-enables SFX to restore.
        ``force=True`` (urgent notify) always snaps to 100% so the announce
        is audible even if SFX mute-all is latched.

        Best-effort: never raises into the wake path; default behaviour unchanged
        if the mixer can't be moved. No robot connection is touched.
        """
        # Speaker amp (PCM,1) back up first — refused while sleep-locked.
        self._amp_restore("wake")
        try:
            # Signal any in-flight fade to stop diving. We do NOT join the fade
            # thread: it's a daemon polling this Event and will exit on its own;
            # restore_full() below overrides whatever level it last set anyway.
            self._volume_fade_cancel.set()
            try:
                from ..expression.animation_audio import pre_silent_volume
                if not force and pre_silent_volume() is not None:
                    self._volume.set_percent(0)
                    _orch().log.info(
                        "volume: kept at 0%% on wake (operator mute-all latched)"
                    )
                    return
            except Exception:
                _orch().log.debug(
                    "volume: SFX-silent check failed; restoring full",
                    exc_info=True,
                )
            self._volume.restore_full()
            _orch().log.info("volume: restored to full on wake")
        except Exception:
            _orch().log.debug("restoring volume on wake failed (non-fatal)", exc_info=True)

    def _reconcile_wake_arm_for_conversation(self) -> None:
        """Folded-app wake-word lockout while awake.

        Wake-word is Sleep/Statue only. While awake (Active / Guard / Puppet /
        mid-chat) this tick **only disarms** — it never re-arms when chat goes
        quiet. Statue (issue #48) is exempt: it keeps the wake-word armed.
        Re-arm happens solely via ``sleep()`` / Sleep-policy reconcile.

        Opt-in (``manage_wake_for_conversation``): the standalone guardian keeps
        historical wake()/sleep() arming; only the folded app enables this.
        """
        if not self._manage_wake_for_conv:
            return
        if self._listener is None or self.state.current == State.SLEEPING:
            return
        # Statue (issue #48) is the one awake state that keeps the wake-word
        # armed — don't fight the Statue arm every supervisor tick.
        if self._wake_word_allowed():
            return
        try:
            from ..behaviours import listening
            if not listening.enabled():
                return
        except Exception:
            pass
        try:
            armed = self._listener.is_armed()
        except Exception:
            _orch().log.debug("is_armed probe failed (non-fatal)", exc_info=True)
            return
        if armed:
            _orch().log.info(
                "awake — disarming wake-word (Sleep-only policy; state=%s)",
                self.state.current.value,
            )
            self._disarm_wake_word()
            self._publish_state()

    def _record_mode(self, reason: str, *, resting: bool | None = None) -> None:
        """Observe completed mode changes without polling the motor or SDK."""
        if self.state.current == State.SLEEPING:
            mode = "sleep"
        elif self._motor_estop.is_set():
            mode = "unknown"
        elif self._guard_mode_active:
            mode = "guard"
        elif self._statue:
            if resting is None:
                owner = getattr(self, "_subconscious", None)
                resting = getattr(owner, "motors_resting", None)
            mode = "statue_rest" if resting is True else "statue"
        elif self._chat_active():
            mode = "chat"
        else:
            mode = "active"
        _orch().mode_history.mode(mode, reason)

    # ---- listening antenna indicator (issue #259) ----------------------------

    def _indicator_mode(self) -> str:
        """Mode as the antenna indicator sees it.

        Statue counts only while it is genuinely waiting (IDLE, no chat), the
        same window in which it arms the wake word. A Statue chat is awake.
        """
        if self.state.current == State.SLEEPING:
            return "sleep"
        if self._motor_estop.is_set():
            return "unknown"
        if self._guard_mode_active:
            return "guard"
        if (self._statue and self.state.current == State.IDLE
                and not self._chat_active()):
            owner = getattr(self, "_subconscious", None)
            resting = getattr(owner, "motors_resting", None)
            return "statue_rest" if resting is True else "statue"
        if self._chat_active():
            return "chat"
        return "active"

    def _noise_wake_listening(self) -> bool:
        """True while noise-to-Statue (issue #63) can fire.

        Same gate as :meth:`_noise_wake_blocked` minus the transient
        in-flight flag, plus a live listener (its mic stream feeds the noise
        tap even while the wake word is paused).
        """
        try:
            return (self._listener is not None
                    and not self._stop.is_set()
                    and self.state.current == State.SLEEPING
                    and not self._guard_mode_active
                    and not self._motor_estop.is_set()
                    and bool(_orch()._noise_wake.user_enabled())
                    and not self._sleep_locked())
        except Exception:
            return False

    def _antenna_indicator_target(self) -> list[float] | None:
        return _orch().antenna_indicator.target_for(
            self._indicator_mode(),
            wake_listening=self._wake_word_armed(),
            noise_listening=self._noise_wake_listening())

    def _present_antennas(self):
        reachy = self._reachy
        if reachy is None:
            return None
        try:
            getter = getattr(reachy, "get_present_antenna_joint_positions", None)
            if callable(getter):
                pose = getter()
            else:
                pose = reachy.get_current_joint_positions()[1]
            return [float(pose[0]), float(pose[1])]
        except Exception:
            _orch().log.debug("antenna indicator: present pose unreadable",
                      exc_info=True)
            return None

    def _antenna_indicator_blocked(self) -> bool:
        try:
            from ..behaviours import antenna as _antenna
            writes = _antenna.allow_writes()
        except Exception:
            writes = False
        return (self._reachy is None or not writes
                or self._motor_estop.is_set() or self._guard_mode_active
                or self._stop.is_set() or self._look_at_busy
                or self._guard_motor_paused)

    def _antenna_indicator_tick(self, *, sync: bool = False) -> bool:
        """Main-loop hook (1 s). Starts a move when the indicator is off.

        ``sync`` runs the move inline (tests). Returns True if a move ran
        (sync) or was started (async). Never raises.
        """
        try:
            t = self._antenna_indicator_thread
            if t is not None and t.is_alive():
                return False
            mode = self._indicator_mode()
            tgt = _orch().antenna_indicator.target_for(
                mode, wake_listening=self._wake_word_armed(),
                noise_listening=self._noise_wake_listening())
            if tgt is None:
                self._antenna_ctrl.reset()
                if self._antenna_indicator_shown is not None:
                    self._antenna_indicator_shown = None
                    self._publish_state()
                return False
            if mode == "statue_rest":
                if self._antenna_indicator_shown is not None:
                    self._antenna_indicator_shown = None
                    self._publish_state()
                return False
            if self._antenna_indicator_blocked():
                return False
            present = self._present_antennas()
            want = self._antenna_ctrl.decide(
                mode, wake=tgt[1] == _orch().antenna_indicator.LEFT_UP,
                noise=tgt[0] == _orch().antenna_indicator.RIGHT_UP, present=present)
            if want is None:
                shown = _orch().antenna_indicator.describe(tgt)
                if present is not None and shown != self._antenna_indicator_shown:
                    self._antenna_indicator_shown = shown
                    self._publish_state()
                return False
            if sync:
                return self._antenna_indicator_move(want)
            self._antenna_indicator_thread = _orch().threading.Thread(
                target=self._antenna_indicator_move, args=(want,),
                name="antenna-indicator", daemon=True)
            self._antenna_indicator_thread.start()
            return True
        except Exception:
            _orch().log.debug("antenna indicator tick failed (non-fatal)",
                      exc_info=True)
            return False

    def _antenna_indicator_move(self, want: list[float]) -> bool:
        """One indicator move under the lifecycle lock. Never raises.

        Holding the lock keeps it from interleaving with sleep / wake /
        noise-to-Statue, which also drive the shared handle.
        """
        if not self._lifecycle_lock.acquire(timeout=0.5):
            return False
        try:
            if (self._antenna_indicator_target() != want
                    or self._antenna_indicator_blocked()):
                return False
            self._antenna_indicator_busy = True
            try:
                # The service publishes an in-flight write before checking our pause.
                if not self._wait_subconscious_motor_idle(2.0):
                    return False
                if self._antenna_indicator_blocked() or self._antenna_indicator_target() != want:
                    return False
                if self._indicator_mode() == "statue_rest":
                    return False
                mode = self._daemon_motor_mode()
                if mode not in (_orch().daemon_motors.MODE_DISABLED, _orch().daemon_motors.MODE_ENABLED):
                    self._antenna_ctrl.note_result(want, ok=False, present=None)
                    return False
                motors_disabled = mode == _orch().daemon_motors.MODE_DISABLED
                if motors_disabled and self._indicator_mode() != "sleep":
                    return False
                shown = _orch().antenna_indicator.describe(want)
                ok = _orch().antenna_indicator.apply_pose(
                    self._reachy, want, motors_disabled=motors_disabled)
            finally:
                self._antenna_indicator_busy = False
            present = self._present_antennas()
            self._antenna_ctrl.note_result(want, ok=ok, present=present)
            if motors_disabled:
                try:
                    from ..subconscious import motor_state
                    motor_state.write_motors_resting()
                except Exception:
                    _orch().log.debug("antenna indicator: write_motors_resting failed",
                              exc_info=True)
            landed = ok and (present is None
                             or _orch().antenna_indicator.matches(present, want))
            if not landed:
                _orch().log.warning("antenna indicator: move did not land "
                            "(ok=%s present=%s want=%s)", ok, present, want)
            self._antenna_indicator_shown = shown if landed else None
            self._publish_state()
            return landed
        except Exception:
            _orch().log.warning("antenna indicator move failed (non-fatal)",
                        exc_info=True)
            return False
        finally:
            self._lifecycle_lock.release()

    # ---- Statue: wait for a wave or a wake-word (issue #48 amendment) -----

    # After leaving Statue for a chat, don't re-enter for this long even if
    # the chat probe still reads inactive (covers a slow conv start).
    STATUE_RETURN_GRACE_S = 5.0

    @staticmethod
    def _restore_stale_listening_hold() -> bool:
        try:
            from ..behaviours import listening
            if listening.held_by_conversation():
                _orch().log.info("listening: stale chat hold from a previous run — restoring")
                return bool(listening.restore_after_conversation())
        except Exception:
            _orch().log.debug("stale listening hold restore failed", exc_info=True)
        return False

    @staticmethod
    def _reset_stale_listening_off() -> bool:
        try:
            from ..behaviours import listening
            return bool(listening.reset_on_boot())
        except Exception:
            _orch().log.debug("listening boot reset failed (non-fatal)", exc_info=True)
            return False

    def _apply_boot_sleep_lock(self) -> bool:
        """Boot-time sleep-lock decision (docs/SLEEP_LOCK.md). Returns True iff a
        persisted lock is in force, after moving the state machine to
        SLEEPING (no subconscious, no motor energise, no boot chat) and
        torquing off whatever the daemon energised on its own start."""
        try:
            had_timer = _orch().sleep_lock.enabled() and _orch().timed_sleep.is_armed()
            # Expiry during downtime still boots asleep for this restart.
            locked = had_timer or _orch().sleep_lock.is_locked()
            if not locked:
                from ..audio import night_volume
                if night_volume.should_sleep_locked_now():
                    locked = _orch().sleep_lock.lock(reason="boot:sleep-quiet")
            if not locked:
                return False
        except Exception:
            _orch().log.debug("boot sleep-lock read failed (non-fatal)", exc_info=True)
            return False
        if self.state.current != State.SLEEPING:
            if not self.state.transition(State.SLEEPING,
                                         reason="boot:sleep_locked"):
                _orch().log.warning("boot: sleep lock set but could not enter "
                            "SLEEPING (state=%s)", self.state.current.value)
                return False
        # The daemon energises the motors on its own start (wake_up_on_start)
        # — after a reboot a locked robot used to sit in SLEEPING holding
        # torque (motor whine). Torque off now (never energise).
        self._boot_torque_off("boot:sleep_locked")
        if had_timer:
            _orch().timed_sleep.reconcile(self._preserve_quiet_sleep_lock)
        _orch().log.info("boot: sleep lock set — staying asleep with torque off "
                 "until a deliberate wake")
        return True

    @staticmethod
    def _boot_animate_enabled() -> bool:
        """``REACHY_SLEEP_LOCK_BOOT_ANIMATE`` (default 1): lower the head with
        ``goto_sleep`` before disabling torque on a locked boot. 0 → just
        disable (the head drops under gravity)."""
        raw = (_orch().os.environ.get("REACHY_SLEEP_LOCK_BOOT_ANIMATE") or "1")
        return raw.strip().lower() not in ("0", "off", "false", "no")

    def _daemon_motor_mode(self) -> str | None:
        """Daemon motor mode (``enabled``/``disabled``/…) or None if unknown."""
        return _orch().daemon_motors.motor_mode()

    def _boot_torque_off(self, reason: str) -> bool:
        """Boot-time torque-off for a sleep-locked / e-stopped start.

        * Daemon already ``disabled`` (e.g. launched with
          ``--no-wake-up-on-start``): no ``goto_sleep`` (it must never
          re-energise a resting robot) — just publish rest.
        * ``enabled``: ``goto_sleep`` first (unless the animate knob is off or
          the e-stop is latched) so the head lowers gently, then disable.
        * Unknown / gravity-compensation: disable without animating.

        Then verify the daemon reports ``disabled`` (one retry, falling back
        to the daemon's own ``set_mode/disabled``). Returns True iff torque is
        confirmed off. Never raises.
        """
        try:
            mode = self._daemon_motor_mode()
            if mode == _orch().daemon_motors.MODE_DISABLED:
                _orch().log.info("%s: daemon motors already disabled — skipping "
                         "goto_sleep (no re-energise)", reason)
                self._publish_motors_resting(reason)
                return True
            animate = (mode == _orch().daemon_motors.MODE_ENABLED
                       and self._boot_animate_enabled())
            _orch().log.warning("%s: daemon motor mode=%s — torque off (animate=%s)",
                        reason, mode, animate)
            self._ensure_torque_off(reason, animate=animate)
            mode = self._daemon_motor_mode()
            if mode is None or mode == _orch().daemon_motors.MODE_DISABLED:
                if mode is None:
                    _orch().log.warning("%s: could not read daemon motor mode to "
                                "verify torque-off", reason)
                    return False
                _orch().log.info("%s: daemon confirms motors disabled", reason)
                return True
            _orch().log.warning("%s: daemon still reports mode=%s after disable — "
                        "retrying", reason, mode)
            self._ensure_torque_off(f"{reason}:retry", animate=False)
            mode = self._daemon_motor_mode()
            if mode != _orch().daemon_motors.MODE_DISABLED:
                _orch().daemon_motors.set_mode_disabled()
                mode = self._daemon_motor_mode()
            if mode == _orch().daemon_motors.MODE_DISABLED:
                _orch().log.info("%s: daemon confirms motors disabled (retry)", reason)
                self._publish_motors_resting(reason)
                return True
            _orch().log.error("%s: motors may still be energised (daemon mode=%s)",
                      reason, mode)
            return False
        except Exception:
            _orch().log.exception("%s: boot torque-off failed (non-fatal)", reason)
            return False

    @staticmethod
    def _publish_motors_resting(reason: str) -> None:
        try:
            from ..subconscious import motor_state
            motor_state.write_motors_resting()
        except Exception:
            _orch().log.debug("%s: write_motors_resting failed", reason, exc_info=True)

    def _restore_persisted_estop(self) -> bool:
        """Restore a persisted ``kill_motors`` latch into ``_motor_estop``.
        Returns True iff the latch was set on disk (and is now set in memory).
        Only the ``enable_motors`` verb clears it."""
        try:
            if not _orch().estop_latch.is_latched():
                return False
        except Exception:
            _orch().log.debug("boot estop-latch read failed (non-fatal)", exc_info=True)
            return False
        self._motor_estop.set()
        rec = _orch().estop_latch.read() or {}
        _orch().log.warning("boot: persisted motor e-stop restored (reason=%s) — "
                    "motors stay off until enable_motors",
                    rec.get("reason"))
        return True

    def _apply_boot_statue(self, boot_mode: str) -> bool:
        """Boot-time Statue decision (called from run() before the listener
        budget is chosen). Returns True iff the guardian boots into Statue —
        i.e. boot mode 'statue' and not already SLEEPING — in which case no
        boot conversation is started."""
        if boot_mode != "statue" or self.state.current == State.SLEEPING:
            return False
        self._wait_in_statue = True
        self._statue = True
        self._set_pose_coexist(True)
        self._wake_origin = _orch().WAKE_ORIGIN_BOOT
        self._wake_return_upgraded = False
        _orch().log.info("statue: boot — waiting for a wave or wake word")
        return True

    @staticmethod
    def _set_pose_coexist(allowed: bool) -> None:
        try:
            from ..guard.pose import set_wakeword_coexist
            set_wakeword_coexist(allowed)
        except Exception:
            _orch().log.debug("pose coexist toggle failed (non-fatal)", exc_info=True)

    def _statue_wait_allowed(self) -> bool:
        """Statue may be (re-)entered: awake, not guarding, no chat, not
        e-stopped, no look-at running. Sleep / Guard / e-stop keep their
        exclusions."""
        return (self.state.current not in (State.SLEEPING,)
                and not self._guard_mode_active
                and not self._chat_active()
                and not self._motor_estop.is_set()
                and not self._look_at_busy)

    def _prepare_statue_budget(self) -> None:
        """Statue holds BOTH the wake-word detectors and the small pose model:
        drop the heavy vision (look-at YOLO-World, guard detector) but keep
        the pose model, then claim wake-word RAM and load the detectors."""
        self._set_pose_coexist(True)
        self._unload_vision(keep_pose=True)
        try:
            from ..core.feature_budget import WAKEWORD, acquire
            acquire(WAKEWORD)
        except Exception:
            _orch().log.debug("acquire wakeword budget (statue) failed (non-fatal)",
                      exc_info=True)
        self._load_wake_models()

    def _enter_statue(self, reason: str, *, resting: bool | None = None) -> None:
        """Enter (or re-enter) Statue: stand still, run the wave detector and
        arm the wake-word. Caller checks :meth:`_statue_wait_allowed`."""
        if self.state.current != State.IDLE:
            try:
                self.state.transition(State.IDLE, reason=f"statue:{reason}")
            except Exception:
                _orch().log.debug("statue: IDLE normalise failed", exc_info=True)
        self._statue = True
        try:
            self._anim_handoff.abort("statue")
        except Exception:
            _orch().log.debug("anim-handoff abort on statue failed", exc_info=True)
        self._prepare_statue_budget()
        self._idle.reset()
        self._arm_wake_word()
        self._wave_on_view_change(settle=True)
        self._publish_state()
        self._notify_wave_loop()
        self._record_mode(_orch().mode_history.trigger(reason), resting=resting)
        _orch().log.info("statue: waiting for a wave or wake word (reason=%s)", reason)

    def _leave_statue(self, reason: str) -> None:
        """Leave Statue for a chat (or an explicit body-only wake): drop the
        wake-word detectors back to the awake vision budget. No-op when not in
        Statue. ``_wait_in_statue`` is kept, so the chat ending returns here."""
        if not self._statue:
            return
        self._statue = False
        self._statue_left_ts = _orch().time.monotonic()
        self._statue_camera_ts = 0.0
        self._set_pose_coexist(False)
        self._anim_handoff_clear()
        self._wave_on_view_change(settle=True)
        self._prepare_vision_budget()
        _orch().log.info("statue: leaving (reason=%s)", reason)

    def _drop_statue(self, reason: str) -> None:
        """Sleep / Guard / e-stop: clear the Statue flag without touching the
        RAM budget (those paths manage it themselves). ``_wait_in_statue`` is
        kept so returning to awake-idle resumes Statue."""
        if not self._statue:
            return
        self._statue = False
        self._statue_left_ts = _orch().time.monotonic()
        self._statue_camera_ts = 0.0
        self._set_pose_coexist(False)
        self._anim_handoff_clear()
        self._wave_on_view_change(settle=True)
        _orch().log.info("statue: suspended (%s)", reason)

    def _reconcile_statue(self, now: float | None = None) -> bool:
        """Poll-loop tick: return to Statue once a chat (or Guard) is over.
        Returns True iff it (re-)entered Statue on this tick."""
        if not self._wait_in_statue or self._statue:
            return False
        now = _orch().time.monotonic() if now is None else now
        if now - self._statue_left_ts < self.STATUE_RETURN_GRACE_S:
            return False
        if not self._statue_wait_allowed():
            return False
        self._enter_statue("idle-again")
        return True

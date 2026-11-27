"""M58 — night-time volume mode: auto-dim during configurable night hours.

User-requested 2026-05-17 ("we should have it night time volume mode
(default 20%) during night time hours (configurable as well)") after a
full shutdown of the services because a 2am wake-word + TTS reply would
wake the house.

Design (M58.1, the substrate):
- A daemon thread polls once a minute and compares wall-clock time against
  the configured window (default 22:00 → 07:00, i.e. wraps midnight).
- On the day→night transition it stores the CURRENT volume (so the day
  level is restored faithfully, whatever it was) and sets PCM to
  ``volume_pct`` (default 20).
- On night→day it restores the stored pre-night level (fallback 100%).
- Config precedence: file override (``~/.local/state/reachy/
  night-volume.json``, editable live by the WebUI) > ``REACHY_NIGHT_VOLUME_*``
  env > defaults. The file is read EVERY tick so WebUI edits apply within
  a minute, no restart.
- The apply is skipped when the level is already where it should be, and
  the phase transition is tracked in the same JSON file so a process
  restart mid-night doesn't re-dim (or worse, "restore" a wrong level).
- While a conversation is live (``chat_active_fn``, defaulting to the
  conversation heartbeat), night dim is skipped so chat can hold the
  speaker at 100%. Outside chat, a drifted-high PCM is re-dimmed.
- Belt-and-braces try/except everywhere — the scheduler must never take
  down the body service (same contract as auto_quiet / power / watchdog).

M58.2 (WebUI panel) consumes config()/set_config()/status(). M58.3
(suspend the wake-word overnight) is deliberately NOT here — needs a
design sign-off (total silence vs emergency wake).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from ..core import mode_history
from ..core.state_paths import persistent_path as _persistent_path
from .volume import VolumeController

log = logging.getLogger("night-volume")

STATE_FILE = _persistent_path("REACHY_NIGHT_VOLUME_FILE", "night-volume.json")

ENV_ENABLED = "REACHY_NIGHT_VOLUME_ENABLED"   # "0" disables (default on)
ENV_START = "REACHY_NIGHT_VOLUME_START"       # "HH:MM" (default 22:00)
ENV_END = "REACHY_NIGHT_VOLUME_END"           # "HH:MM" (default 07:00)
ENV_PCT = "REACHY_NIGHT_VOLUME_PCT"           # int percent (default 20)
ENV_QUIET_NOTIF = "REACHY_NIGHT_QUIET_NOTIFICATIONS"  # "1" holds notifications overnight

DEFAULT_START = "22:00"
DEFAULT_END = "07:00"
DEFAULT_PCT = 20
DEFAULT_QUIET_NOTIF = False
POLL_S = 60.0
# Issue #46 item 3: skip set_quiet_window when the implied until has not
# moved by more than one poll. Minute-by-minute countdown of the same
# window end must not fsync the quiet file all night.
QUIET_DEADLINE_SLOP_S = 60.0


def _parse_hhmm(text: str) -> int | None:
    """'HH:MM' → minutes-since-midnight, or None on any malformation."""
    try:
        h, m = str(text).strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return None


def is_night(now_minutes: int, start: str, end: str) -> bool:
    """True when ``now_minutes`` (minutes since midnight) falls inside the
    [start, end) window. Handles the wrap-midnight case (22:00→07:00) and
    the degenerate start==end (window never active)."""
    s, e = _parse_hhmm(start), _parse_hhmm(end)
    if s is None or e is None or s == e:
        return False
    if s < e:
        return s <= now_minutes < e
    return now_minutes >= s or now_minutes < e


def _read_state_file() -> dict:
    try:
        if STATE_FILE.exists():
            d = json.loads(STATE_FILE.read_text())
            if isinstance(d, dict):
                return d
    except Exception:
        log.debug("night-volume state file unreadable (non-fatal)",
                  exc_info=True)
    return {}


def _write_state_file(d: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(d, indent=2))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, STATE_FILE)
    except Exception:
        log.debug("night-volume state write failed (non-fatal)", exc_info=True)


def config() -> dict:
    """Effective config: file override > env > defaults. Read per tick."""
    file_cfg = _read_state_file()

    def _pick(file_key: str, env_var: str, default):
        if file_key in file_cfg and file_cfg[file_key] is not None:
            return file_cfg[file_key]
        env = os.environ.get(env_var)
        return env if env is not None else default

    enabled_raw = _pick("enabled", ENV_ENABLED, "1")
    enabled = str(enabled_raw).strip().lower() not in ("0", "false", "no", "off")
    start = str(_pick("start", ENV_START, DEFAULT_START))
    end = str(_pick("end", ENV_END, DEFAULT_END))
    try:
        pct = max(0, min(100, int(_pick("volume_pct", ENV_PCT, DEFAULT_PCT))))
    except Exception:
        pct = DEFAULT_PCT
    if _parse_hhmm(start) is None:
        start = DEFAULT_START
    if _parse_hhmm(end) is None:
        end = DEFAULT_END
    quiet_raw = _pick("quiet_notifications", ENV_QUIET_NOTIF,
                      "1" if DEFAULT_QUIET_NOTIF else "0")
    quiet_notifications = str(quiet_raw).strip().lower() not in ("0", "false", "no", "off")
    cfg = {"enabled": enabled, "start": start, "end": end, "volume_pct": pct,
           "quiet_notifications": quiet_notifications}
    # No override means legacy daily behaviour, including the old API shape.
    sunday = file_cfg.get("sunday_end")
    if sunday is not None and _same_window_shape(start, end, str(sunday)):
        cfg["sunday_end"] = str(sunday)
    return cfg


def _same_window_shape(start: str, end: str, other_end: str) -> bool:
    """Only extend Saturday night into Sunday morning, never shorten it."""
    s, e, other = _parse_hhmm(start), _parse_hhmm(end), _parse_hhmm(other_end)
    # Sunday morning is the end of Saturday's *overnight* quiet window.
    # A daytime schedule does not have a Sunday-morning extension.
    return (s is not None and e is not None and other is not None
            and s > e and e <= other < s)


def _effective_end(now: datetime, cfg: dict) -> str:
    """Sunday morning belongs to Saturday night, not Sunday night."""
    sunday = cfg.get("sunday_end")
    if not sunday:
        return cfg["end"]
    s, e = _parse_hhmm(cfg["start"]), _parse_hhmm(cfg["end"])
    now_minutes = now.hour * 60 + now.minute
    end_day = (now + timedelta(days=1) if s is not None and e is not None
               and s > e and now_minutes >= s else now)
    return sunday if end_day.weekday() == 6 else cfg["end"]


def cap_raise(pct: int, now: datetime | None = None) -> int:
    """Cap a volume raise at the night ``volume_pct`` while quiet hours are on.

    Outside the window (or when disabled) ``pct`` is unchanged. Used by every
    ``restore_full`` / wake / chat raise so a night wave cannot jump to 100%.
    """
    try:
        pct = int(pct)
    except (TypeError, ValueError):
        pct = 100
    pct = max(0, min(100, pct))
    try:
        st = status(now)
    except Exception:
        return pct
    if st.get("phase") != "night":
        return pct
    try:
        night = int(st.get("volume_pct", DEFAULT_PCT))
    except (TypeError, ValueError):
        night = DEFAULT_PCT
    return min(pct, max(0, min(100, night)))


def day_restore_percent(pre_night) -> int:
    """Morning un-dim target: stored day level, never 0.

    If ``pre_night`` is 0 / missing / unreadable, fall back to the configured
    day preference (``user_settings.volume_pct``) and then 100.
    """
    try:
        v = int(pre_night) if pre_night is not None else None
    except (TypeError, ValueError):
        v = None
    if v is not None and v > 0:
        return max(1, min(100, v))
    try:
        from ..core import user_settings
        pref = user_settings.get("volume_pct", 100)
        pref_i = int(pref) if pref is not None else 100
        if pref_i > 0:
            return max(1, min(100, pref_i))
    except Exception:
        pass
    return 100


def held_wake() -> bool:
    """True when the owner deliberately woke/unlocked inside this window."""
    return bool(_read_state_file().get("held_wake"))


def note_held_wake() -> None:
    """Remember a deliberate wake/unlock so the scheduler does not re-sleep."""
    d = _read_state_file()
    d["held_wake"] = True
    _write_state_file(d)


def note_held_wake_if_night(now: datetime | None = None) -> bool:
    """Note a held wake only during the night phase.

    A daytime Wake / sleep_unlock must not set held_wake — that would
    suppress tonight's scheduled Sleep (quiet) lock (issue #132).
    """
    try:
        if status(now).get("phase") != "night":
            return False
        note_held_wake()
        return True
    except Exception:
        return False


def should_sleep_locked_now(now: datetime | None = None) -> bool:
    """True when a boot / scheduler tick should enter Sleep (quiet) locked.

    False outside the window, when disabled, or after a deliberate wake
    inside this window.
    """
    try:
        if held_wake():
            return False
        return status(now).get("phase") == "night"
    except Exception:
        return False


def _chat_wait_s() -> float:
    """How long to wait on a live chat before Sleep (quiet) still fires."""
    try:
        from ..core import user_settings
        v = user_settings.get("idle_sleep_s")
        if v is not None:
            return max(0.0, float(v))
    except Exception:
        pass
    return 300.0


def request_scheduled_sleep() -> bool:
    """Ask the guardian to Sleep with the scheduled lock. No speech."""
    try:
        from ..core import live_contracts
        return bool(live_contracts.write_guardian_request(
            live_contracts.VERB_SLEEP, arg="quiet"))
    except Exception:
        log.debug("scheduled Sleep (quiet) request failed", exc_info=True)
        return False


def _clear_window_flags(state: dict) -> None:
    state.pop("held_wake", None)
    state.pop("sleep_requested", None)
    state.pop("chat_block_since", None)


def set_config(*, enabled: bool | None = None, start: str | None = None,
               end: str | None = None, volume_pct: int | None = None,
               quiet_notifications: bool | None = None,
               sunday_end: str | None = None) -> dict:
    """WebUI write path: merge the given fields into the file override.

    Validates HH:MM and clamps pct; raises ValueError on malformed times so
    the route can 400 instead of silently persisting garbage."""
    d = _read_state_file()
    if enabled is not None:
        d["enabled"] = bool(enabled)
    if quiet_notifications is not None:
        d["quiet_notifications"] = bool(quiet_notifications)
    if start is not None:
        if _parse_hhmm(start) is None:
            raise ValueError(f"start must be HH:MM, got {start!r}")
        d["start"] = start
    if end is not None:
        if _parse_hhmm(end) is None:
            raise ValueError(f"end must be HH:MM, got {end!r}")
        d["end"] = end
    if sunday_end is not None:
        if sunday_end == "":
            d.pop("sunday_end", None)
        else:
            if _parse_hhmm(sunday_end) is None:
                raise ValueError(f"sunday_end must be HH:MM, got {sunday_end!r}")
            d["sunday_end"] = sunday_end
    new_start = d.get("start") or config()["start"]
    new_end = d.get("end") or config()["end"]
    if d.get("sunday_end") and not _same_window_shape(
            str(new_start), str(new_end), str(d["sunday_end"])):
        raise ValueError("sunday_end must extend an overnight window without reaching the next start")
    if volume_pct is not None:
        d["volume_pct"] = max(0, min(100, int(volume_pct)))
    _write_state_file(d)
    return config()


def status(now: datetime | None = None) -> dict:
    """Current phase + config — the WebUI badge payload."""
    cfg = config()
    t = now or datetime.now()
    minutes = t.hour * 60 + t.minute
    night = cfg["enabled"] and is_night(minutes, cfg["start"], _effective_end(t, cfg))
    persisted = _read_state_file()
    return {
        **cfg,
        "phase": ("disabled" if not cfg["enabled"]
                  else "night" if night else "day"),
        "applied_phase": persisted.get("applied_phase"),
        "pre_night_volume": persisted.get("pre_night_volume"),
    }


@dataclass
class NightVolumeScheduler:
    """One-minute poll loop applying the night/day volume transitions."""

    controller: VolumeController | None = None
    poll_s: float = POLL_S
    # Injected so the audio module stays decoupled from notifications: called
    # with the seconds until the window end to (re)open a notification quiet
    # window while in the night phase. None => notification-hold is not wired.
    quiet_fn: Callable[[float], None] | None = None
    # When True, an active conversation owns the speaker at 100%. Night dim
    # must not pull it back down; chat exit restores the pre-chat (night) level.
    chat_active_fn: Callable[[], bool] | None = None

    def __post_init__(self) -> None:
        self._ctl = self.controller or VolumeController()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_quiet_until: float | None = None

    def _chat_active(self) -> bool:
        """True while a conversation is live (chat owns the speaker at 100%)."""
        fn = self.chat_active_fn
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            log.debug("night-volume: chat_active_fn failed", exc_info=True)
            return False

    @staticmethod
    def _sfx_master_muted() -> bool:
        """True when SFX mute-all latched speakers to 0% (pre_silent_volume set).

        Master gate default-off alone does not latch volume — only the top-bar
        Mute all / set_sound_enabled(False) path does. Night dim must not raise
        PCM while that latch is active.
        """
        try:
            from reachy_subconscious_expression_app.expression import animation_audio as aa
            if aa.sound_enabled():
                return False
            return aa.pre_silent_volume() is not None
        except Exception:
            return False

    @staticmethod
    def _sfx_latched_pct() -> int | None:
        """Day/true level stored in the SFX mute-all latch, if any."""
        try:
            from reachy_subconscious_expression_app.expression import animation_audio as aa
            return aa.pre_silent_volume()
        except Exception:
            return None

    @staticmethod
    def _rewrite_sfx_latch(pct: int) -> bool:
        """Point mute-all latch at ``pct`` so unmute restores the right level."""
        try:
            from reachy_subconscious_expression_app.expression import animation_audio as aa
            return aa.rewrite_pre_silent_volume(pct)
        except Exception:
            return False

    # ---- one tick --------------------------------------------------------

    def tick(self, now: datetime | None = None) -> str:
        """Returns a small verdict string for tests/logging."""
        cfg = config()
        state = _read_state_file()
        if not cfg["enabled"]:
            if any(k in state for k in ("held_wake", "sleep_requested",
                                        "chat_block_since")):
                _clear_window_flags(state)
                _write_state_file(state)
            return "disabled"
        t = now or datetime.now()
        minutes = t.hour * 60 + t.minute
        night = is_night(minutes, cfg["start"], _effective_end(t, cfg))
        applied = state.get("applied_phase")

        # Notification hold: while in the night phase, open a quiet window
        # that expires at the window end — so non-critical notifications are
        # batched overnight and delivered in one morning summary. A new
        # scheduler (mid-night restart) still opens once; later ticks skip
        # unless the implied until moved by more than QUIET_DEADLINE_SLOP_S
        # (window-end edit, clock jump). Critical urgency still drains
        # during quiet (batching bypass). Spoken delivery still requires
        # Announcement TTS. Best-effort.
        if night:
            try:
                self._maybe_hold_notifications(t, cfg)
            except Exception:
                log.debug("night-volume: quiet-notifications refresh failed",
                          exc_info=True)
        else:
            self._last_quiet_until = None

        if night and applied != "night":
            # A leftover daytime held_wake must not suppress this window.
            state.pop("held_wake", None)
            # day → night: remember the day level, then dim — unless a live chat
            # owns the speaker at 100%. Record the phase so we don't retry every
            # tick; chat exit restores the pre-chat (night) level itself.
            if self._chat_active():
                current = self._ctl.current_percent()
                if current is not None:
                    state["pre_night_volume"] = current
                state["applied_phase"] = "night"
                _write_state_file(state)
                log.info(
                    "night-volume: skipped dim — chat active (pre_night=%s)",
                    state.get("pre_night_volume"),
                )
                slept = self._maybe_request_sleep(state)
                return slept if slept == "deferred-chat" else "skipped-chat"
            muted = self._sfx_master_muted()
            if muted:
                # PCM is 0% under mute-all — true day level is the SFX latch.
                latched = self._sfx_latched_pct()
                if latched is not None:
                    state["pre_night_volume"] = latched
                else:
                    current = self._ctl.current_percent()
                    if current is not None and current > 0:
                        state["pre_night_volume"] = current
                state["applied_phase"] = "night"
                _write_state_file(state)
                log.info(
                    "night-volume: skipped dim — SFX mute-all (pre_night=%s)",
                    state.get("pre_night_volume"),
                )
                self._maybe_request_sleep(state)
                return "skipped-sfx-mute"
            current = self._ctl.current_percent()
            if current is not None:
                # Always record the pre-night level even when it equals the
                # night target; omitting it causes the night→day restore to
                # fall back to 100% instead of the true pre-night value.
                state["pre_night_volume"] = current
            ok = self._ctl.set_percent(cfg["volume_pct"])
            if not ok:
                return "dim-failed"   # retry next tick; don't record phase
            state["applied_phase"] = "night"
            _write_state_file(state)
            mode_history.policy("cap", True, volume_pct=cfg["volume_pct"])
            log.info("night-volume: dimmed to %d%% (day level was %s)",
                     cfg["volume_pct"], state.get("pre_night_volume"))
            self._maybe_request_sleep(state)
            return "dimmed"

        if not night and applied == "night":
            # Sleep lock (docs/SLEEP_LOCK.md): never RAISE the mixer (PCM and
            # PCM,1) while the robot is asleep — defer the morning restore
            # (phase stays "night") until it is awake again. Clear window
            # flags only once we actually leave the night phase.
            if _robot_sleeping():
                return "deferred-sleeping"
            _clear_window_flags(state)
            # night → day: restore the stored day level. Never 0 — a dim
            # captured while muted would otherwise un-dim to silence.
            restore = day_restore_percent(state.get("pre_night_volume"))
            if self._sfx_master_muted():
                # Keep speakers at 0%; rewrite mute-all latch so unmute → day %.
                if self._rewrite_sfx_latch(restore):
                    mode_history.policy("cap", False)
                state["applied_phase"] = "day"
                _write_state_file(state)
                log.info(
                    "night-volume: day while mute-all — latch rewrite to %d%%",
                    restore,
                )
                return "skipped-sfx-mute"
            ok = self._ctl.set_percent(restore)
            if not ok:
                return "restore-failed"
            state["applied_phase"] = "day"
            _write_state_file(state)
            mode_history.policy("cap", False)
            log.info("night-volume: restored day level %d%%", restore)
            return "restored"

        # Already in the right phase. During a live chat never pull the speaker
        # down; the chat re-assert loop holds 100%. Outside chat, if PCM has
        # drifted above the night target (e.g. a chat restored poorly), re-dim.
        # Sleep (quiet) is requested as a side effect and only becomes the
        # verdict when volume does not also need a re-dim.
        slept = self._maybe_request_sleep(state) if night else None
        if night and applied == "night" and not self._chat_active():
            cur = self._ctl.current_percent()
            target = int(cfg["volume_pct"])
            if cur is not None and cur > target + 2:
                if self._sfx_master_muted():
                    return slept or "noop"
                ok = self._ctl.set_percent(target)
                if ok:
                    mode_history.policy("cap", True, volume_pct=target)
                    log.info(
                        "night-volume: re-dimmed to %d%% (was %s, chat not active)",
                        target, cur,
                    )
                    return "re-dimmed"
                return "dim-failed"
        return slept or "noop"

    def _maybe_request_sleep(self, state: dict) -> str | None:
        """Enter Sleep (quiet) locked once per window, after chat/idle wait."""
        if held_wake() or state.get("held_wake"):
            return None
        if state.get("sleep_requested"):
            return None
        if self._chat_active():
            started = state.get("chat_block_since")
            if started is None:
                state["chat_block_since"] = time.time()
                _write_state_file(state)
                return "deferred-chat"
            try:
                waited = time.time() - float(started)
            except (TypeError, ValueError):
                waited = 0.0
            if waited < _chat_wait_s():
                return "deferred-chat"
        if request_scheduled_sleep():
            state["sleep_requested"] = True
            state.pop("chat_block_since", None)
            _write_state_file(state)
            log.info("night-volume: requested Sleep (quiet) with scheduled lock")
            return "sleep-requested"
        return None

    def _maybe_hold_notifications(self, now: datetime, cfg: dict) -> None:
        """Open the overnight quiet window at most once per unchanged deadline.

        ``set_quiet_window`` fsyncs. Calling it every 60 s poll wrote a
        byte-identical until all night (#46 item 3). Compare the implied
        until (``now + remaining``) so a minute-by-minute countdown of the
        same window end is a no-op, while a moved end or a new scheduler
        still writes once.
        """
        if not cfg.get("quiet_notifications") or self.quiet_fn is None:
            return
        secs = self._seconds_until_end(now, _effective_end(now, cfg))
        implied_until = now.timestamp() + secs
        last = self._last_quiet_until
        if last is not None and abs(implied_until - last) <= QUIET_DEADLINE_SLOP_S:
            return
        self.quiet_fn(secs)
        self._last_quiet_until = implied_until

    @staticmethod
    def _seconds_until_end(now: datetime, end: str) -> float:
        """Seconds from ``now`` until the next occurrence of the HH:MM window
        end — so the notification quiet window expires (and the morning batch is
        delivered) right when the night window closes."""
        end_min = _parse_hhmm(end)
        if end_min is None:
            return 0.0
        # Compare real instants instead of wall-clock minutes: overnight
        # windows can cross a DST transition (13 wall hours may be 12 or 14
        # elapsed hours). For naive now, timestamp() uses the OS local TZ.
        # For aware now, it uses that timezone's transition rules.
        end_time = now.replace(hour=end_min // 60, minute=end_min % 60,
                               second=0, microsecond=0)
        now_epoch = now.timestamp()
        if end_time.timestamp() <= now_epoch:
            end_time += timedelta(days=1)
        return max(0.0, end_time.timestamp() - now_epoch)

    # ---- thread plumbing ---------------------------------------------------

    def run_loop(self) -> None:
        cfg = config()
        log.info("night-volume: scheduler started (enabled=%s window=%s→%s "
                 "pct=%d poll=%ds)", cfg["enabled"], cfg["start"], cfg["end"],
                 cfg["volume_pct"], int(self.poll_s))
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("night-volume: tick raised; continuing")
            self._stop.wait(self.poll_s)
        log.info("night-volume: scheduler stopped")

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        t = threading.Thread(target=self.run_loop,
                             name="night-volume-scheduler", daemon=True)
        self._thread = t
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
        # Join so an in-flight tick finishes before teardown moves on
        # (no last-tick file/mixer write racing shutdown). Bounded;
        # the loop wakes from _stop.wait() immediately on set.
        t = getattr(self, "_thread", None)
        if t is not None:
            t.join(timeout=2.0)


def _robot_sleeping() -> bool:
    """True iff the guardian publishes SLEEPING (best-effort; False on any
    read problem so day restore is never wedged by a missing file)."""
    try:
        from ..core.live_contracts import read_guardian_state
        gs = read_guardian_state()
        return bool(isinstance(gs, dict)
                    and str(gs.get("state") or "").upper() == "SLEEPING")
    except Exception:
        return False


def _open_notification_quiet(seconds: float) -> None:
    """Open/refresh a notification quiet window (lazy import keeps the audio
    module decoupled from the notifications package)."""
    from ..notifications import set_quiet_window
    set_quiet_window(seconds)


def _conv_is_active() -> bool:
    """True while a conversation owns the speaker.

    Prefer the conv-alive heartbeat (inject reader). Also treat a fresh
    conversation-activity stamp as live so night dim stays skipped when the
    local pipeline is chatting but CONV_ALIVE was slow to appear (Refs #53).
    """
    try:
        from ..agents.completion_handler import CONV_ALIVE_MAX_AGE_S, conv_app_is_active
        if conv_app_is_active():
            return True
        from ..conscious.conv_activity import conversation_activity_age_s
        return conversation_activity_age_s() <= CONV_ALIVE_MAX_AGE_S
    except Exception:
        return False


def spawn_default_scheduler() -> NightVolumeScheduler:
    """Construct from env/file config + start the daemon thread.

    Wires the notification-hold seam so that, when ``quiet_notifications`` is on,
    the night phase also batches notifications until morning. Also skips dimming
    while a conversation is live (chat owns the speaker at 100%)."""
    sched = NightVolumeScheduler(
        quiet_fn=_open_notification_quiet,
        chat_active_fn=_conv_is_active,
    )
    sched.start()
    return sched

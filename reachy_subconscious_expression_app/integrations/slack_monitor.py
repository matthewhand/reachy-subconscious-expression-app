"""Inbound Slack channel monitoring — watch selected channels and raise a user
notification for new messages.

OUTBOUND Slack (:mod:`.slack`) posts reachy's OWN events TO a channel. This is
the INBOUND direction: poll ``conversations.history`` on each MONITORED channel
and, for each new message, enqueue a :class:`NotificationRequest`. The existing
M20 notification pipeline (classifier + quiet hours + snooze + coalescing) then
decides whether/how to actually announce it — so "decide if a notification is
needed" is handled by the same brain that gates every other notification.

Config (``slack-monitors.json``): ``{channel_id: {"name", "policy"}}`` where
policy is ``"all"`` (every new message) or ``"mentions"`` (only messages with an
@mention). A message whose text starts with ``NOTIFICATION:`` (case-insensitive)
is always announced through the notification pipeline with the prefix stripped
and the LLM classifier bypassed; quiet hours, snooze, sleep and
no-audio-while-asleep still apply. Other messages follow ``slack_unprefixed``
(``classify`` default, or ``ignore``). Bot/agent posts pass through and are
named from ``username`` / ``bot_profile.name``. Cursors
(``slack-monitor-cursors.json``): ``{channel_id: last_ts}`` — advanced from
the newest raw Slack ts (including bots and system subtypes) so a bot-only
channel cannot stall the cursor. A stored cursor older than
``REACHY_SLACK_CURSOR_MAX_AGE_S`` (default 6 h) is re-seeded to the newest
ts without enqueueing (logged once) so a July cursor cannot replay months of
backlog on deploy. Each poll enqueues at most
``REACHY_SLACK_MAX_ENQUEUE_PER_POLL`` (default 5) messages per channel; the
rest become one ``N more Slack messages`` line. A ``channel_not_found``
monitor is logged once then backed off. The FIRST poll of a newly-monitored
channel only seeds the cursor (no backlog flood); only messages arriving
AFTER you start monitoring notify.

Requires ``SLACK_BOT_TOKEN`` with read scopes (``channels:read`` +
``channels:history``; ``groups:*`` for private) and the bot invited to the
channel. No token / no monitored channels ⇒ the poll is a cheap no-op.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional

from ..core.state_paths import persistent_path

log = logging.getLogger("slack_monitor")

MONITORS_FILE: Path = persistent_path(
    "REACHY_SLACK_MONITORS_FILE", "slack-monitors.json")
CURSORS_FILE: Path = persistent_path(
    "REACHY_SLACK_MONITOR_CURSORS_FILE", "slack-monitor-cursors.json")

VALID_POLICIES = ("all", "mentions")
DEFAULT_POLICY = "all"

# Unprefixed messages: classify (default, today's LLM gate) or ignore.
VALID_UNPREFIXED = ("classify", "ignore")
DEFAULT_UNPREFIXED = "classify"

# Case-insensitive; leading whitespace ok. The rest of the line is spoken.
_NOTIFICATION_PREFIX_RE = re.compile(r"^\s*NOTIFICATION:\s*", re.IGNORECASE)

# A monitor that keeps returning channel_not_found is logged once, then we
# stop hammering Slack every poll tick until backoff expires.
CHANNEL_NOT_FOUND_BACKOFF_S = 15 * 60.0
_channel_backoff_until: dict[str, float] = {}
_channel_not_found_logged: set[str] = set()
_stale_cursor_logged: set[str] = set()

ENV_POLL_S = "REACHY_SLACK_MONITOR_POLL_S"
_DEFAULT_POLL_S = 30.0

# Skip replaying a cursor that has sat untouched longer than this (a July
# cursor must not dump three months of bot traffic on the first poll after
# deploy). 0 disables the guard (used by synthetic-ts tests).
ENV_CURSOR_MAX_AGE_S = "REACHY_SLACK_CURSOR_MAX_AGE_S"
DEFAULT_CURSOR_MAX_AGE_S = 6 * 3600.0

# Burst cap per channel per poll. Overflow is one summarised line.
ENV_MAX_ENQUEUE_PER_POLL = "REACHY_SLACK_MAX_ENQUEUE_PER_POLL"
DEFAULT_MAX_ENQUEUE_PER_POLL = 5

# Bot Slack status while ≥1 channel is monitored (cleared when none). Shown on
# the bot's profile so people in the workspace can see it's relaying to the
# physical robot. Needs the ``users.profile:write`` scope.
ENV_STATUS_TEXT = "REACHY_SLACK_STATUS_TEXT"
ENV_STATUS_EMOJI = "REACHY_SLACK_STATUS_EMOJI"
_DEFAULT_STATUS_TEXT = "Notifying via Reachy"
_DEFAULT_STATUS_EMOJI = ":robot_face:"


# ---- small JSON file helpers ---------------------------------------------

def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001
        log.debug("slack_monitor: %s unreadable (non-fatal)", path, exc_info=True)
        return {}


def _write_json(path: Path, d: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---- config: monitored channels + per-channel policy ---------------------

def monitors() -> dict:
    """Monitored ``channel_id -> {name, policy}``. Empty when none."""
    out: dict = {}
    for cid, cfg in _read_json(MONITORS_FILE).items():
        if not isinstance(cfg, dict):
            continue
        policy = cfg.get("policy", DEFAULT_POLICY)
        out[cid] = {
            "name": str(cfg.get("name", cid)),
            "policy": policy if policy in VALID_POLICIES else DEFAULT_POLICY,
        }
    return out


def set_monitor(channel_id: str, *, monitor: bool, name: str | None = None,
                policy: str | None = None) -> dict:
    """Turn monitoring on/off for a channel (+ set its policy). Returns the
    updated monitors map. Disabling also drops the channel's cursor so a later
    re-enable starts fresh (no backlog replay)."""
    channel_id = (channel_id or "").strip()
    if not channel_id:
        raise ValueError("channel_id required")
    d = _read_json(MONITORS_FILE)
    if monitor:
        cur = d.get(channel_id) if isinstance(d.get(channel_id), dict) else {}
        if name is not None:
            cur["name"] = str(name).strip() or channel_id
        cur.setdefault("name", channel_id)
        p = policy if policy in VALID_POLICIES else cur.get("policy", DEFAULT_POLICY)
        cur["policy"] = p if p in VALID_POLICIES else DEFAULT_POLICY
        d[channel_id] = cur
    else:
        d.pop(channel_id, None)
        _drop_cursor(channel_id)
    _write_json(MONITORS_FILE, d)
    return monitors()


# ---- cursors (last-seen ts per channel) ----------------------------------

def _read_cursors() -> dict:
    return {k: str(v) for k, v in _read_json(CURSORS_FILE).items()}


def _write_cursors(c: dict) -> None:
    _write_json(CURSORS_FILE, c)


def _drop_cursor(channel_id: str) -> None:
    c = _read_cursors()
    if c.pop(channel_id, None) is not None:
        _write_cursors(c)


def _passes_policy(msg: dict, policy: str) -> bool:
    if policy == "mentions":
        return "<@" in (msg.get("text") or "")  # any @mention
    return True  # 'all'


def is_notification_prefixed(text: str) -> bool:
    """True iff ``text`` starts with ``NOTIFICATION:`` (case-insensitive)."""
    return bool(_NOTIFICATION_PREFIX_RE.match(text or ""))


def strip_notification_prefix(text: str) -> str:
    """Strip a leading ``NOTIFICATION:`` prefix; unchanged if not present."""
    return _NOTIFICATION_PREFIX_RE.sub("", text or "", count=1).strip()


def unprefixed_mode() -> str:
    """``classify`` (default) or ``ignore`` for messages without the prefix."""
    try:
        from .slack import config
        mode = str((config() or {}).get("slack_unprefixed") or DEFAULT_UNPREFIXED)
    except Exception:  # noqa: BLE001
        mode = DEFAULT_UNPREFIXED
    mode = mode.strip().lower()
    return mode if mode in VALID_UNPREFIXED else DEFAULT_UNPREFIXED


def _sender_label(msg: dict, display_name) -> str:
    """Human display name, else bot ``username`` / ``bot_profile.name``."""
    uid = str(msg.get("user") or "").strip()
    if uid:
        return display_name(uid)
    profile = msg.get("bot_profile") or {}
    if not isinstance(profile, dict):
        profile = {}
    return (
        str(msg.get("username") or "").strip()
        or str(profile.get("name") or "").strip()
        or str(msg.get("bot_id") or "").strip()
    )


def _prefixed_classification(stripped: str) -> dict:
    """Pre-classified payload: always announce, never critical (quiet/sleep)."""
    spoken = (stripped or "").strip()[:240] or "Notification."
    return {
        "urgency": "high",
        "intent": "inform",
        "spoken_announcement": spoken,
        "prosody": "calm",
        "mood_category": "curious",
    }


def _ts_newer(a: str, b: str) -> bool:
    try:
        return float(a) > float(b)
    except (TypeError, ValueError):
        return str(a) > str(b)


def _ts_le(a: str, b: str) -> bool:
    return not _ts_newer(a, b)


def reset_history_backoff() -> None:
    """Test helper: clear in-memory channel_not_found + stale-cursor logs."""
    _channel_backoff_until.clear()
    _channel_not_found_logged.clear()
    _stale_cursor_logged.clear()


def cursor_max_age_s() -> float:
    """Seconds after which a stored cursor is re-seeded, not replayed.

    ``0`` (or a negative value) disables the guard. Invalid env → default 6 h.
    """
    raw = os.environ.get(ENV_CURSOR_MAX_AGE_S)
    if raw is None:
        return DEFAULT_CURSOR_MAX_AGE_S
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_CURSOR_MAX_AGE_S


def max_enqueue_per_poll() -> int:
    """Per-channel enqueue cap for one poll. ``<= 0`` means uncapped."""
    raw = os.environ.get(ENV_MAX_ENQUEUE_PER_POLL)
    if raw is None:
        return DEFAULT_MAX_ENQUEUE_PER_POLL
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_ENQUEUE_PER_POLL


def _cursor_is_stale(oldest: str, now: float, max_age_s: float) -> bool:
    if not oldest or max_age_s <= 0:
        return False
    try:
        ts = float(oldest)
    except (TypeError, ValueError):
        return True
    return (now - ts) > max_age_s


# ---- bot status (reflects "I'm relaying to the robot") -------------------

def sync_bot_status(*, client=None) -> dict | None:
    """Reflect the monitor state in the bot's Slack profile status: set a custom
    status (default "Notifying via Reachy" 🤖) while ANY channel is monitored,
    and CLEAR it when none are. Idempotent + best-effort — never raises; returns
    the API result, or None when skipped (no token). Needs the
    ``users.profile:write`` scope (a ``missing_scope`` result is logged, not
    raised)."""
    active = bool(monitors())
    if client is not None:
        cl = client
    else:
        from .slack import KEY_BOT_TOKEN, SlackClient, _secret
        token = _secret(KEY_BOT_TOKEN)
        if not token:
            return None
        cl = SlackClient(token)
    if active:
        text = os.environ.get(ENV_STATUS_TEXT) or _DEFAULT_STATUS_TEXT
        emoji = os.environ.get(ENV_STATUS_EMOJI) or _DEFAULT_STATUS_EMOJI
    else:
        text, emoji = "", ""  # clear
    try:
        res = cl.set_status(text, emoji=emoji)
        if not res.get("ok"):
            log.warning("slack_monitor: set bot status failed: %s "
                        "(needs users.profile:write scope)", res.get("error"))
        else:
            log.info("slack_monitor: bot status %s",
                     "set: %r" % text if active else "cleared")
        return res
    except Exception:  # noqa: BLE001
        log.exception("slack_monitor: set bot status raised (non-fatal)")
        return None


# ---- the poll ------------------------------------------------------------

def poll_once(*, client=None, queue=None, now: float | None = None) -> int:
    """Poll every monitored channel once; enqueue a notification per NEW message
    (per policy). Returns the count enqueued. Best-effort: a failing channel is
    logged + skipped. No-op without a bot token or monitored channels. First
    sight of a channel only seeds the cursor — no backlog flood. A cursor
    older than :func:`cursor_max_age_s` is re-seeded without enqueueing.
    ``now`` is the wall clock (epoch seconds) used for the stale check;
    tests inject it."""
    mons = monitors()
    if not mons:
        return 0
    if client is not None:
        cl = client
    else:
        from .slack import KEY_BOT_TOKEN, SlackClient, _secret
        token = _secret(KEY_BOT_TOKEN)
        if not token:
            return 0
        cl = SlackClient(token)
    if queue is not None:
        q = queue
    else:
        from ..notifications.nqueue import default_queue
        q = default_queue()
    from ..notifications.models import NotificationRequest

    cursors = _read_cursors()
    enqueued = 0
    # Per-poll user-name cache so repeated lookups in one batch don't each
    # make a separate users.info call.
    user_cache: dict[str, str] = {}

    def _display_name(uid: str) -> str:
        if not uid:
            return ""
        if uid in user_cache:
            return user_cache[uid]
        try:
            r = cl.users_info(uid)
            name = r.get("display_name", uid) if r.get("ok") else uid
        except Exception:  # noqa: BLE001
            name = uid
        user_cache[uid] = name
        return name

    unprefixed = unprefixed_mode()
    now_mono = time.monotonic()
    now_wall = time.time() if now is None else float(now)
    max_age_s = cursor_max_age_s()
    cap = max_enqueue_per_poll()

    for cid, cfg in mons.items():
        try:
            if now_mono < _channel_backoff_until.get(cid, 0.0):
                continue
            oldest = cursors.get(cid, "")
            res = cl.channel_history(cid, oldest=oldest)
            if not res.get("ok"):
                err = str(res.get("error") or "unknown")
                if err == "channel_not_found":
                    _channel_backoff_until[cid] = (
                        now_mono + CHANNEL_NOT_FOUND_BACKOFF_S)
                    if cid not in _channel_not_found_logged:
                        log.warning(
                            "slack_monitor: history failed for %s: "
                            "channel_not_found — backing off %.0fs",
                            cid, CHANNEL_NOT_FOUND_BACKOFF_S)
                        _channel_not_found_logged.add(cid)
                    continue
                log.warning("slack_monitor: history failed for %s: %s",
                            cid, err)
                continue
            _channel_backoff_until.pop(cid, None)
            _channel_not_found_logged.discard(cid)
            name = cfg.get("name", cid)
            policy = cfg.get("policy", DEFAULT_POLICY)
            newest = oldest
            raw_latest = str(res.get("latest_ts") or "")
            if raw_latest and (not newest or _ts_newer(raw_latest, newest)):
                newest = raw_latest
            pending: list[NotificationRequest] = []
            for m in res.get("messages", []):
                ts = str(m.get("ts", "") or "")
                if ts and (not newest or _ts_newer(ts, newest)):
                    newest = ts
                if not oldest:
                    continue  # first sync: seed the cursor, don't replay history
                if ts and _ts_le(ts, oldest):
                    continue  # Slack oldest is sometimes inclusive
                if not _passes_policy(m, policy):
                    continue
                text = (m.get("text") or "").strip()
                if not text:
                    continue
                prefixed = is_notification_prefixed(text)
                if prefixed:
                    text = strip_notification_prefix(text)
                    if not text:
                        continue
                elif unprefixed == "ignore":
                    continue
                sender = _sender_label(m, _display_name)
                # Build a relay-style title so the LLM classifier has full
                # context: "Slack #general — Matt" → "Matt said sweet on Slack"
                title = f"Slack #{name}" + (f" — {sender}" if sender else "")
                # Spoken intro is set explicitly so TTS says e.g.
                # "Matt says, via Slack." before the content rather than
                # the generic "Message from Slack #general."
                intro_text = (
                    f"{sender} says, via Slack." if sender
                    else f"Message via Slack #{name}."
                )
                extra: dict = {}
                if prefixed:
                    extra = {
                        "urgency": "high",
                        "data": {"classified": _prefixed_classification(text)},
                    }
                pending.append(NotificationRequest(
                    message=text,
                    title=title,
                    source=f"slack:{cid}",
                    intro_text=intro_text,
                    **extra,
                ))
            if newest and newest != oldest:
                cursors[cid] = newest
            if _cursor_is_stale(oldest, now_wall, max_age_s):
                if cid not in _stale_cursor_logged:
                    try:
                        age_s = now_wall - float(oldest)
                    except (TypeError, ValueError):
                        age_s = float("inf")
                    log.info(
                        "slack_monitor: stale cursor for %s "
                        "(age=%.0fs > %.0fs) — re-seeding to %s, "
                        "not replaying backlog",
                        cid, age_s, max_age_s, newest or oldest)
                    _stale_cursor_logged.add(cid)
                continue
            _stale_cursor_logged.discard(cid)
            overflow = 0
            if cap > 0 and len(pending) > cap:
                overflow = len(pending) - cap
                pending = pending[:cap]
            for req in pending:
                q.enqueue(req, source=f"slack:{cid}")
                enqueued += 1
            if overflow:
                q.enqueue(
                    NotificationRequest(
                        message=f"{overflow} more Slack messages",
                        title=f"Slack #{name}",
                        source=f"slack:{cid}",
                        intro_text=f"Message via Slack #{name}.",
                    ),
                    source=f"slack:{cid}")
                enqueued += 1
                log.info(
                    "slack_monitor: capped %s at %d; summarised %d more",
                    cid, cap, overflow)
        except Exception:  # noqa: BLE001
            log.exception("slack_monitor: channel %s poll failed (non-fatal)", cid)
    _write_cursors(cursors)
    return enqueued


# ---- background scheduler ------------------------------------------------

def _poll_interval_s() -> float:
    try:
        return max(5.0, float(os.environ.get(ENV_POLL_S, _DEFAULT_POLL_S)))
    except (TypeError, ValueError):
        return _DEFAULT_POLL_S


class SlackMonitorScheduler:
    """Daemon poll loop (modelled on the integrations dispatcher). Calls
    :func:`poll_once` on a fixed cadence; a raise inside can't take the loop
    down. Cheap no-op while nothing is monitored / no token."""

    def __init__(self, *, poll_s: float | None = None) -> None:
        self._poll_s = poll_s if poll_s is not None else _poll_interval_s()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="slack-monitor", daemon=True)
        self._thread.start()
        log.info("slack monitor scheduler started (poll=%.0fs)", self._poll_s)

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                n = poll_once()
                if n:
                    log.info("slack monitor: enqueued %d notification(s)", n)
            except Exception:  # noqa: BLE001
                log.exception("slack monitor poll loop iteration failed")
            self._stop.wait(self._poll_s)


def spawn_default_monitor() -> "SlackMonitorScheduler | None":
    """Start the Slack-monitor daemon (called by the WebUI server at startup —
    the network-capable process). Always starts: poll_once is a cheap no-op
    while nothing is monitored / no token, and the operator can toggle channels
    live (the monitor set + token are re-read each tick, no restart). Never
    raises into the caller's startup."""
    try:
        sched = SlackMonitorScheduler()
        sched.start()
        return sched
    except Exception:  # noqa: BLE001
        log.exception("slack monitor: failed to start (non-fatal)")
        return None

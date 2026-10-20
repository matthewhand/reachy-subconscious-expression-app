"""Cost guard for OpenAI Realtime voice sessions (issue #71).

OpenAI Realtime bills per audio token, so a session that is left open is
spending money. This module is the POLICY half of the guard. It is pure
and clock-injectable, so it can be unit-tested; the enforcing handler is in
``conversation.guarded_realtime``.

Rules (env can only LOWER these hard caps, never raise them):

* Off by default. ``REACHY_RT_ENABLED`` must be on.
* Explicit start. A one-shot *arm* (WebUI button or voice tool) is needed,
  and it expires after ``ARM_TTL_S``. The next openai-pipeline wake uses it.
  A local-chat handoff (``request_handoff``) starts that session immediately
  without sleeping or waiting for a second wake word.
* Model ``gpt-realtime-mini`` only. Anything else is forced to mini.
* 60 s per session, 120 s per local day, and $0.20 per local day estimated
  from ``response.done`` usage at mini prices.
* One session at a time.
* Refused while sleep-locked or e-stopped, or without
  ``REACHY_OPENAI_REALTIME_KEY``. ``OPENAI_API_KEY`` is never consulted.

The ledger reserves a session's full time when it is authorised. It is then
settled to the real usage on release, so a crash mid-session still counts
against the day.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ..core.state_paths import persistent_path

log = logging.getLogger("realtime-guard")

MINI_MODEL = "gpt-realtime-mini"
ALLOWED_MODELS = frozenset({MINI_MODEL})
OPENAI_BASE_URL = "https://api.openai.com/v1"

HARD_MAX_SESSION_S = 60.0
HARD_DAILY_S = 120.0
HARD_DAILY_USD = 0.20
HARD_IDLE_S = 15.0
HARD_MAX_OUTPUT_TOKENS = 1024
DEFAULT_MAX_OUTPUT_TOKENS = 1024
BACKSTOP_GRACE_S = 5.0
ARM_TTL_S = 120.0
MIN_SESSION_S = 5.0
# Issue #88 — the wake-word audio loop used to re-open the arm file
# (usually missing) on every model on every block. Serve a cached
# snapshot for this long; in-process arm/disarm invalidate immediately.
ARM_STATUS_CACHE_TTL_S = 0.5

# USD per 1M tokens, gpt-realtime-mini (checked 2026-10-20).
PRICES_PER_1M: dict[str, float] = {
    "audio_in": 10.0,
    "audio_in_cached": 0.30,
    "audio_out": 20.0,
    "text_in": 0.60,
    "text_in_cached": 0.06,
    "text_out": 2.40,
    "image_in": 0.80,
}

ENV_ENABLED = "REACHY_RT_ENABLED"
ENV_LEDGER = "REACHY_RT_LEDGER_FILE"
ENV_ARM = "REACHY_RT_ARM_FILE"
LEDGER_BASENAME = "realtime-budget.json"
ARM_BASENAME = "realtime-arm.json"

_TRUE = {"1", "true", "yes", "on"}


# ------------------------------------------------------------------ config
def _num(env: Mapping[str, str], key: str, default: float, hard: float,
         lo: float = 0.0) -> float:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError):
        log.warning("%s=%r is not a number; using %s", key, raw, default)
        return default
    if v <= lo:
        log.warning("%s=%r must be > %s; using %s", key, raw, lo, default)
        return default
    if v > hard:
        log.warning("%s=%r exceeds the hard cap %s; clamped", key, raw, hard)
        return hard
    return v


_CFG_ENV_KEYS = (
    ENV_ENABLED,
    "REACHY_RT_MAX_S",
    "REACHY_RT_DAILY_S",
    "REACHY_RT_DAILY_USD",
    "REACHY_RT_IDLE_S",
    "REACHY_RT_MAX_OUTPUT_TOKENS",
)
_cfg_cache: tuple[tuple[str | None, ...], "GuardConfig"] | None = None


@dataclass(frozen=True)
class GuardConfig:
    enabled: bool
    max_session_s: float
    daily_s: float
    daily_usd: float
    idle_s: float
    max_output_tokens: int

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "GuardConfig":
        global _cfg_cache
        use_os = env is None
        env = os.environ if use_os else env
        key = tuple(env.get(k) for k in _CFG_ENV_KEYS)
        if use_os:
            cached = _cfg_cache
            if cached is not None and cached[0] == key:
                return cached[1]
        enabled = str(env.get(ENV_ENABLED, "")).strip().lower() in _TRUE
        cfg = cls(
            enabled=enabled,
            max_session_s=_num(env, "REACHY_RT_MAX_S", HARD_MAX_SESSION_S, HARD_MAX_SESSION_S),
            daily_s=_num(env, "REACHY_RT_DAILY_S", HARD_DAILY_S, HARD_DAILY_S),
            daily_usd=_num(env, "REACHY_RT_DAILY_USD", HARD_DAILY_USD, HARD_DAILY_USD),
            idle_s=_num(env, "REACHY_RT_IDLE_S", HARD_IDLE_S, HARD_IDLE_S),
            max_output_tokens=int(_num(env, "REACHY_RT_MAX_OUTPUT_TOKENS",
                                       DEFAULT_MAX_OUTPUT_TOKENS, HARD_MAX_OUTPUT_TOKENS)),
        )
        if use_os:
            _cfg_cache = (key, cfg)
        return cfg


def resolve_model(requested: str | None) -> str:
    """Return the realtime model to use. Anything outside the allow-list is
    forced to mini, with a WARN."""
    m = (requested or "").strip()
    if m in ALLOWED_MODELS:
        return m
    if m:
        log.warning("realtime model %r is not allowed by the cost guard; using %s",
                    m, MINI_MODEL)
    return MINI_MODEL


def realtime_key() -> str | None:
    from ..wakewords import pipeline_map
    return pipeline_map.realtime_key()


# ------------------------------------------------------------------ cost
def _get(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _n(obj: Any, name: str) -> float:
    try:
        return float(_get(obj, name) or 0)
    except (TypeError, ValueError):
        return 0.0


def estimate_cost(usage: Any) -> float:
    """USD for one ``response.done`` usage block at mini prices. Accepts the
    SDK object or a plain dict; missing fields count as zero."""
    if not usage:
        return 0.0
    p = PRICES_PER_1M
    inp = _get(usage, "input_token_details")
    out = _get(usage, "output_token_details")
    cached = _get(inp, "cached_tokens_details")
    a_in, t_in, i_in = _n(inp, "audio_tokens"), _n(inp, "text_tokens"), _n(inp, "image_tokens")
    a_c = min(_n(cached, "audio_tokens"), a_in)
    t_c = min(_n(cached, "text_tokens"), t_in)
    cost = ((a_in - a_c) * p["audio_in"] + a_c * p["audio_in_cached"]
            + (t_in - t_c) * p["text_in"] + t_c * p["text_in_cached"]
            + i_in * p["image_in"]
            + _n(out, "audio_tokens") * p["audio_out"]
            + _n(out, "text_tokens") * p["text_out"])
    return cost / 1e6


# ------------------------------------------------------------------ files
def ledger_path() -> Path:
    return persistent_path(ENV_LEDGER, LEDGER_BASENAME)


def arm_path() -> Path:
    return persistent_path(ENV_ARM, ARM_BASENAME)


def _atomic_write(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_lock = threading.RLock()

# (arm_path, fetched_at, raw rec or None). Expiry is re-checked against
# the injected clock so a cached rec can die without another open.
_arm_status_cache: tuple[str, float, dict | None] | None = None


def _invalidate_arm_status_cache() -> None:
    global _arm_status_cache
    _arm_status_cache = None


def _store_arm_status_cache(path: str, at: float, rec: dict | None) -> None:
    global _arm_status_cache
    _arm_status_cache = (path, at, rec)


def _arm_rec_live(rec: dict | None, now: float) -> dict | None:
    if rec is None:
        return None
    try:
        if float(rec.get("expires_at", 0)) <= now:
            return None
    except (TypeError, ValueError):
        return None
    return rec


def _read_arm_file(path: Path) -> dict | None:
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    return rec


# ------------------------------------------------------------------ ledger
class Ledger:
    """Per-local-day usage. ``{"days": {"YYYY-MM-DD": {seconds, usd, sessions}}}``.

    A file that exists but can't be parsed means the day counts as SPENT. A
    corrupt ledger fails closed, never open.
    """

    KEEP_DAYS = 14

    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time):
        self.path = path or ledger_path()
        self.clock = clock

    def _day(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self.clock()))

    def _load(self) -> dict | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"days": {}}
        except OSError:
            return None
        try:
            doc = json.loads(raw)
            if not isinstance(doc, dict) or not isinstance(doc.get("days", {}), dict):
                return None
            doc.setdefault("days", {})
            return doc
        except ValueError:
            return None

    def today(self) -> dict:
        with _lock:
            doc = self._load()
            if doc is None:
                return {"seconds": float("inf"), "usd": float("inf"), "sessions": 0,
                        "corrupt": True}
            d = doc["days"].get(self._day()) or {}
            return {"seconds": float(d.get("seconds", 0.0)),
                    "usd": float(d.get("usd", 0.0)),
                    "sessions": int(d.get("sessions", 0))}

    def remaining(self, cfg: GuardConfig) -> tuple[float, float]:
        t = self.today()
        return (max(0.0, cfg.daily_s - t["seconds"]), max(0.0, cfg.daily_usd - t["usd"]))

    def charge(self, seconds: float = 0.0, usd: float = 0.0, sessions: int = 1,
               day: str | None = None) -> None:
        with _lock:
            doc = self._load()
            if doc is None:
                log.error("realtime ledger unreadable; refusing to overwrite it")
                return
            key = day or self._day()
            d = doc["days"].setdefault(key, {"seconds": 0.0, "usd": 0.0, "sessions": 0})
            d["seconds"] = round(max(0.0, float(d.get("seconds", 0)) + seconds), 3)
            d["usd"] = round(max(0.0, float(d.get("usd", 0)) + usd), 6)
            d["sessions"] = int(d.get("sessions", 0)) + sessions
            for old in sorted(doc["days"])[:-self.KEEP_DAYS]:
                doc["days"].pop(old, None)
            _atomic_write(self.path, doc)


# ------------------------------------------------------------------ arm
def arm(source: str = "webui", clock: Callable[[], float] = time.time) -> dict:
    now = clock()
    rec = {"source": str(source), "armed_at": now, "expires_at": now + ARM_TTL_S,
           "id": uuid.uuid4().hex[:12]}
    with _lock:
        path = arm_path()
        _atomic_write(path, rec)
        _store_arm_status_cache(str(path), now, rec)
    log.info("realtime test ARMED by %s (expires in %ds)", source, int(ARM_TTL_S))
    return rec


def arm_status(clock: Callable[[], float] = time.time) -> dict | None:
    now = clock()
    path = arm_path()
    key = str(path)
    with _lock:
        cached = _arm_status_cache
        if (cached is not None
                and cached[0] == key
                and (now - cached[1]) < ARM_STATUS_CACHE_TTL_S
                and (now - cached[1]) >= 0):
            return _arm_rec_live(cached[2], now)
        rec = _read_arm_file(path)
        _store_arm_status_cache(key, now, rec)
        return _arm_rec_live(rec, now)


def disarm() -> None:
    with _lock:
        try:
            arm_path().unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("could not remove realtime arm file", exc_info=True)
        _invalidate_arm_status_cache()


def consume_arm(clock: Callable[[], float] = time.time) -> bool:
    with _lock:
        ok = arm_status(clock=clock) is not None
        disarm()
        return ok


# ------------------------------------------------------------------ chat handoff
def request_handoff() -> None:
    """Mark that the next ConvManager session should authorise OpenAI Realtime
    even if the live persona's pipeline is local (okay_nabu chat → test)."""
    global _handoff
    with _lock:
        _handoff = True
    log.info("realtime chat handoff requested")


def handoff_pending() -> bool:
    return _handoff


def consume_handoff() -> bool:
    """One-shot. True if a chat handoff was waiting."""
    global _handoff
    with _lock:
        ok = _handoff
        _handoff = False
        return ok


# ------------------------------------------------------------------ gate
@dataclass
class Ticket:
    id: str
    model: str
    limit_s: float
    reserved_s: float
    usd_budget: float
    source: str
    day: str = ""
    connected: bool = False
    released: bool = False
    used: bool = False  # claimed by a handler; one handler per ticket


@dataclass
class Decision:
    ok: bool
    reason: str
    ticket: Ticket | None = None


_active: Ticket | None = None
_handoff: bool = False


def active_ticket() -> Ticket | None:
    return _active


def claim_ticket() -> Ticket | None:
    """Hand the active ticket to exactly ONE handler instance."""
    with _lock:
        t = _active
        if t is None or t.used or t.released:
            return None
        t.used = True
        return t


def _precheck(cfg: GuardConfig, *, locked: bool, estopped: bool,
              clock: Callable[[], float], ledger: Ledger,
              require_arm: bool = True) -> str | None:
    if not cfg.enabled:
        return "disabled"
    if locked:
        return "sleep_locked"
    if estopped:
        return "estopped"
    if _active is not None and not _active.released:
        return "busy"
    if require_arm and arm_status(clock=clock) is None:
        return "not_armed"
    if not realtime_key():
        return "no_key"
    rem_s, rem_usd = ledger.remaining(cfg)
    if rem_s < MIN_SESSION_S:
        return "daily_seconds_spent"
    if rem_usd <= 0.0:
        return "daily_usd_spent"
    return None


def lock_state() -> tuple[bool, bool]:
    """(sleep_locked, estopped) from the shared latch files."""
    from ..behaviours import estop_latch, sleep_lock
    try:
        locked = bool(sleep_lock.is_locked())
    except Exception:
        locked = False
    try:
        estopped = bool(estop_latch.is_latched())
    except Exception:
        estopped = False
    return locked, estopped


def can_arm(cfg: GuardConfig | None = None, *, clock: Callable[[], float] = time.time,
            locked: bool = False, estopped: bool = False) -> str | None:
    """Why an arm would be pointless right now (``None`` = fine)."""
    cfg = cfg or GuardConfig.from_env()
    return _precheck(cfg, locked=locked, estopped=estopped, clock=clock,
                     ledger=Ledger(clock=clock), require_arm=False)


def authorize(cfg: GuardConfig | None = None, *, locked: bool, estopped: bool,
              clock: Callable[[], float] = time.time, requested_model: str | None = None,
              ledger: Ledger | None = None) -> Decision:
    """Gate one session. On success: consume the arm, reserve seconds, and
    install the active ticket."""
    global _active
    cfg = cfg or GuardConfig.from_env()
    ledger = ledger or Ledger(clock=clock)
    with _lock:
        why = _precheck(cfg, locked=locked, estopped=estopped, clock=clock, ledger=ledger)
        if why:
            log.warning("OpenAI realtime session REFUSED: %s", why)
            return Decision(False, why)
        src = (arm_status(clock=clock) or {}).get("source", "?")
        if not consume_arm(clock=clock):
            return Decision(False, "not_armed")
        rem_s, rem_usd = ledger.remaining(cfg)
        limit = min(cfg.max_session_s, rem_s)
        ledger.charge(seconds=limit, usd=0.0, sessions=1)
        t = Ticket(id=uuid.uuid4().hex[:12], model=resolve_model(requested_model),
                   limit_s=limit, reserved_s=limit, usd_budget=rem_usd, source=str(src),
                   day=ledger._day())
        _active = t
        log.warning("OpenAI realtime session AUTHORISED: model=%s limit=%.0fs "
                    "usd_left=%.3f (armed by %s)", t.model, limit, rem_usd, src)
        return Decision(True, "ok", t)


def release(ticket: Ticket | None, *, used_s: float | None = None,
            usd: float = 0.0, clock: Callable[[], float] = time.time) -> None:
    """Settle a ticket (idempotent). ``used_s=None`` means the handler did not
    report. If it never connected, the reservation is refunded; otherwise the
    full reservation stands."""
    global _active
    if ticket is None:
        return
    with _lock:
        if ticket.released:
            return
        ticket.released = True
        if used_s is None:
            used_s = ticket.reserved_s if ticket.connected else 0.0
        # Settle on the day the seconds were reserved (a session spanning
        # midnight stays on its start day).
        Ledger(clock=clock).charge(seconds=float(used_s) - ticket.reserved_s,
                                   usd=max(0.0, float(usd)), sessions=0,
                                   day=ticket.day or None)
        if _active is ticket:
            _active = None
        log.warning("OpenAI realtime session RELEASED: used=%.1fs usd=%.4f",
                    used_s, usd)


def status(clock: Callable[[], float] = time.time) -> dict:
    """Snapshot for the WebUI. Never includes a key."""
    cfg = GuardConfig.from_env()
    led = Ledger(clock=clock)
    today = led.today()
    rem_s, rem_usd = led.remaining(cfg)
    a = arm_status(clock=clock)
    return {
        "enabled": cfg.enabled,
        "armed": a is not None,
        "arm_expires_in_s": (max(0, int(a["expires_at"] - clock())) if a else None),
        "model": MINI_MODEL,
        "key_present": bool(realtime_key()),
        "max_session_s": cfg.max_session_s,
        "idle_s": cfg.idle_s,
        "daily_s": cfg.daily_s,
        "daily_usd": cfg.daily_usd,
        "used_s": today["seconds"] if today["seconds"] != float("inf") else None,
        "used_usd": today["usd"] if today["usd"] != float("inf") else None,
        "remaining_s": rem_s,
        "remaining_usd": round(rem_usd, 4),
        "active": _active is not None and not _active.released,
    }


def wants_realtime_chat(model_name: str | None,
                        clock: Callable[[], float] = time.time) -> bool:
    """True when this wake should open an OpenAI Realtime chat (overriding an
    ``idle`` mode): guard enabled, armed, and the word's pipeline is openai."""
    try:
        if not GuardConfig.from_env().enabled or arm_status(clock=clock) is None:
            return False
        from ..wakewords import pipeline_map
        return pipeline_map.pipeline_for(model_name).conversation == pipeline_map.CONVERSATION_OPENAI
    except Exception:
        log.debug("wants_realtime_chat failed", exc_info=True)
        return False


def realtime_test_live(clock: Callable[[], float] = time.time) -> bool:
    """True when the guard is enabled and the one-shot arm is live.

    One env parse + one (cached) arm-file read. Never opens a session.
    Used by the wake-word loop to snapshot the exemption once per block.
    """
    try:
        return GuardConfig.from_env().enabled and arm_status(clock=clock) is not None
    except Exception:
        return False


def _reset_for_tests() -> None:
    global _active, _handoff, _cfg_cache
    with _lock:
        _active = None
        _handoff = False
        _invalidate_arm_status_cache()
        _cfg_cache = None

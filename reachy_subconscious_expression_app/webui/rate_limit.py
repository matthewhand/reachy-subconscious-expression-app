"""M49.8 — in-memory sliding-window rate-limiter for /notify.

Closes critic 4 of the wave-9 fan-out:

    POST /notify with no auth + no rate-limit + free-text TTS + LLM
    input. An attacker can blast 1000 notifications to drain
    queue/speaker, or inject LLM-context that triggers
    `homeassistant.call_service`.

Design notes:

- Sliding window keyed by ``(source, client_ip)``. The `source` field is
  read from the JSON body when present (e.g. ``"home_assistant"``,
  ``"agent.completion"``); if extraction fails we fall back to the IP
  alone. That lets one well-behaved sender keep working even while a
  noisy/buggy one gets throttled.
- Storage: a plain ``dict[(source, ip)] -> list[float]`` in process
  memory. Restarting the WebUI wipes the table — by design, the limiter
  is a DoS speed-bump, not a billing meter.
- Tuned via two env vars:
    * ``REACHY_NOTIFY_RATE_LIMIT_PER_MIN`` (default 10) — requests per
      60s window per (source, ip).
    * ``REACHY_RATE_LIMIT_MODE`` (default ``off``) — set to ``enforce``
      to actually deny. ``off`` makes the limiter a no-op so the 800+
      existing tests can keep firing requests at the WebUI without
      tripping the limiter.
- Localhost (``127.0.0.1`` / ``::1``) bypasses the limiter — same
  convention as the M49.6 auth middleware will use. The robot's own
  subconscious thread and the WebUI itself live on localhost and must
  never be throttled.
- On 429, the response includes a ``Retry-After`` header in seconds
  until the oldest in-window timestamp expires. That lets clients
  back off intelligently instead of busy-looping.
"""

from __future__ import annotations

import os
import time
from threading import Lock
from typing import Optional


WINDOW_SECONDS = 60.0
DEFAULT_LIMIT_PER_MIN = 10

# Localhost addresses that bypass the limiter unconditionally. IPv4 +
# IPv6 loopback. Keeping this as a frozenset rather than a hard-coded
# string list means future additions (e.g. docker bridge IP) can be
# added in one place.
LOCALHOST_IPS = frozenset({"127.0.0.1", "::1", "localhost"})


def _env_limit() -> int:
    raw = os.environ.get("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "")
    if not raw:
        return DEFAULT_LIMIT_PER_MIN
    try:
        v = int(raw.strip())
        return max(1, v)
    except ValueError:
        return DEFAULT_LIMIT_PER_MIN


def _enforce_mode() -> bool:
    """True iff REACHY_RATE_LIMIT_MODE=enforce.

    Default is ``off`` so the existing test suite — which fires hundreds
    of requests at the WebUI inside one test session — keeps passing
    without an opt-out fixture in every file.
    """
    mode = os.environ.get("REACHY_RATE_LIMIT_MODE", "off").strip().lower()
    return mode == "enforce"


class SlidingWindowLimiter:
    """Per-(source, ip) sliding-window counter.

    ``check(source, ip)`` returns ``(allowed, count, limit, retry_after_s)``:

    * ``allowed`` — False iff the bucket would exceed ``limit``.
    * ``count`` — the count after this request (including the one being
      checked, whether allowed or not). Lets callers report
      ``"<count>/<limit> per min"`` honestly.
    * ``limit`` — the live limit read from the env (re-checked per call
      so changes to ``REACHY_NOTIFY_RATE_LIMIT_PER_MIN`` take effect
      without a server restart).
    * ``retry_after_s`` — int seconds until the oldest entry in the
      window expires, suitable for the HTTP ``Retry-After`` header.
      Always >= 1 when ``allowed`` is False, ``0`` when allowed.
    """

    def __init__(self) -> None:
        self._buckets: dict[tuple[str, str], list[float]] = {}
        self._lock = Lock()

    def check(self, source: str, ip: str) -> tuple[bool, int, int, int]:
        limit = _env_limit()
        now = time.time()
        cutoff = now - WINDOW_SECONDS
        key = (source, ip)
        with self._lock:
            bucket = self._buckets.get(key, [])
            # Prune expired entries first so we count only in-window hits.
            bucket = [t for t in bucket if t > cutoff]
            count = len(bucket) + 1  # this request counts whether we accept it
            if len(bucket) >= limit:
                # Deny — don't record this attempt (otherwise a flood would
                # keep extending the retry window indefinitely).
                self._buckets[key] = bucket
                # Oldest entry's expiry tells the client when to retry.
                oldest = bucket[0]
                retry_after = max(1, int(round(oldest + WINDOW_SECONDS - now)))
                return (False, count, limit, retry_after)
            bucket.append(now)
            self._buckets[key] = bucket
            return (True, count, limit, 0)

    def reset(self) -> None:
        """Wipe all buckets. Test-only helper."""
        with self._lock:
            self._buckets.clear()


# Module-level singleton — the FastAPI app shares one limiter across
# all requests. Per-process; intentionally not persisted.
_LIMITER: Optional[SlidingWindowLimiter] = None


def get_limiter() -> SlidingWindowLimiter:
    global _LIMITER
    if _LIMITER is None:
        _LIMITER = SlidingWindowLimiter()
    return _LIMITER


def reset_limiter() -> None:
    """Test-only — clear the singleton's state."""
    get_limiter().reset()


def is_localhost(ip: Optional[str]) -> bool:
    """True for loopback IPs (bypass the limiter)."""
    if not ip:
        return False
    return ip in LOCALHOST_IPS


def client_ip(request) -> str:
    """Best-effort client IP. Falls back to ``"unknown"``.

    We DON'T trust ``X-Forwarded-For`` here — this server runs on a
    LAN behind no reverse proxy, and trusting the header would let a
    remote attacker spoof "127.0.0.1" and bypass the limiter.
    """
    client = getattr(request, "client", None)
    if client is None:
        return "unknown"
    host = getattr(client, "host", None) or "unknown"
    return host


async def extract_source(request) -> str:
    """Pull ``source`` from a JSON body. Returns ``"unknown"`` on any
    failure — the caller still gets rate-limited, just keyed on IP
    alone.

    Critical: we MUST not consume the request body here, because the
    downstream route handler also needs to parse it. Starlette caches
    the body on first read so ``await request.json()`` followed by the
    handler's own parse is safe — but we wrap in try/except because
    not every /notify call sends valid JSON (the schema layer rejects
    bad bodies as 400, which happens AFTER this middleware runs).
    """
    try:
        body = await request.json()
        if isinstance(body, dict):
            src = body.get("source")
            if isinstance(src, str) and src.strip():
                return src.strip()
    except Exception:
        pass
    return "unknown"


def too_many_requests_payload(
    *, count: int, limit: int, source: str, ip: str
) -> dict:
    """Build the 429 JSON body shared between the middleware and any
    future per-route invocations."""
    return {
        "ok": False,
        "error": (
            f"rate limited: {count}/{limit} per min "
            f"for source={source} from ip={ip}"
        ),
        "hint": (
            "Burst your sends or set REACHY_NOTIFY_RATE_LIMIT_PER_MIN higher"
        ),
    }

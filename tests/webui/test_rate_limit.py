"""M49.8 — rate-limiter unit + HTTP tests.

Two layers of coverage:

1. Unit tests against the SlidingWindowLimiter class directly — fast,
   no FastAPI plumbing, isolated to the sliding-window arithmetic.
2. HTTP tests against the WebUI's TestClient with REACHY_RATE_LIMIT_MODE
   flipped to "enforce" — confirms the middleware wires up + emits the
   429 envelope + Retry-After header the spec promises.
"""

from __future__ import annotations

import pytest


# ---------- unit tests on SlidingWindowLimiter ---------------------------


def test_limiter_allows_below_threshold(monkeypatch):
    """10 fast requests from the same (source, ip) should all be allowed."""
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "10")
    from reachy_subconscious_expression_app.webui.rate_limit import (
        SlidingWindowLimiter,
    )
    lim = SlidingWindowLimiter()
    for i in range(10):
        allowed, count, limit, retry = lim.check("ha", "192.168.1.50")
        assert allowed is True, f"request {i+1} unexpectedly denied"
        assert limit == 10
        assert retry == 0


def test_limiter_denies_above_threshold(monkeypatch):
    """The 11th request inside one minute trips the limit."""
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "10")
    from reachy_subconscious_expression_app.webui.rate_limit import (
        SlidingWindowLimiter,
    )
    lim = SlidingWindowLimiter()
    for _ in range(10):
        lim.check("ha", "192.168.1.50")
    allowed, count, limit, retry = lim.check("ha", "192.168.1.50")
    assert allowed is False
    assert count == 11
    assert limit == 10
    assert retry >= 1  # Retry-After in seconds


def test_limiter_different_sources_isolated(monkeypatch):
    """Two different sources from the same IP get independent buckets."""
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "10")
    from reachy_subconscious_expression_app.webui.rate_limit import (
        SlidingWindowLimiter,
    )
    lim = SlidingWindowLimiter()
    for _ in range(10):
        assert lim.check("ha", "192.168.1.50")[0] is True
    # Different source — fresh bucket.
    for i in range(10):
        allowed, _, _, _ = lim.check("agent", "192.168.1.50")
        assert allowed is True, f"source=agent request {i+1} denied"


def test_limiter_different_ips_isolated(monkeypatch):
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "5")
    from reachy_subconscious_expression_app.webui.rate_limit import (
        SlidingWindowLimiter,
    )
    lim = SlidingWindowLimiter()
    for _ in range(5):
        lim.check("ha", "192.168.1.50")
    assert lim.check("ha", "192.168.1.50")[0] is False
    # Same source from a different IP — fresh bucket.
    assert lim.check("ha", "192.168.1.51")[0] is True


def test_limiter_env_default(monkeypatch):
    """No env override → default = 10/min."""
    monkeypatch.delenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", raising=False)
    from reachy_subconscious_expression_app.webui.rate_limit import (
        SlidingWindowLimiter,
    )
    lim = SlidingWindowLimiter()
    for _ in range(10):
        assert lim.check("ha", "1.2.3.4")[0] is True
    assert lim.check("ha", "1.2.3.4")[0] is False


def test_limiter_env_malformed_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "not-a-number")
    from reachy_subconscious_expression_app.webui.rate_limit import (
        SlidingWindowLimiter,
    )
    lim = SlidingWindowLimiter()
    for _ in range(10):
        assert lim.check("ha", "1.2.3.4")[0] is True
    assert lim.check("ha", "1.2.3.4")[0] is False


def test_is_localhost():
    from reachy_subconscious_expression_app.webui.rate_limit import is_localhost
    assert is_localhost("127.0.0.1") is True
    assert is_localhost("::1") is True
    assert is_localhost("localhost") is True
    assert is_localhost("192.168.1.50") is False
    assert is_localhost("") is False
    assert is_localhost(None) is False


# ---------- HTTP-level integration tests --------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path):
    """TestClient with a fresh notification queue + a fresh limiter."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app import notifications as notif_mod
    from reachy_subconscious_expression_app.notifications import NotificationQueue
    from reachy_subconscious_expression_app.webui import rate_limit as rl
    from reachy_subconscious_expression_app.webui import server

    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(notif_mod, "_DEFAULT_QUEUE", fresh_queue)
    # Reset the module-level singleton so state doesn't bleed across tests.
    rl._LIMITER = None
    return TestClient(server.app)


def _post_notify(client, source: str, headers: dict | None = None):
    """Helper — POST /notify with `source` in the body so the limiter has
    a real bucket key (instead of falling back to ip-only)."""
    return client.post(
        "/notify",
        json={"message": "ping", "source": source},
        headers=headers or {},
    )


def test_off_mode_bypasses_limiter(client, monkeypatch):
    """REACHY_RATE_LIMIT_MODE=off (conftest default) lets all 50 through."""
    monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "off")
    for i in range(50):
        r = _post_notify(client, "ha")
        assert r.status_code == 200, f"req {i+1} unexpectedly throttled in off mode"


def test_localhost_bypass_when_enforce(client, monkeypatch):
    """Even in enforce mode, loopback IPs bypass. TestClient's host is
    `testclient` which we treat as loopback (same convention as the auth
    module)."""
    monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "enforce")
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "10")
    for i in range(15):
        r = _post_notify(client, "ha")
        assert r.status_code == 200, (
            f"req {i+1} unexpectedly throttled despite localhost bypass: {r.json()}"
        )


def test_enforce_mode_429_after_eleventh(client, monkeypatch):
    """Spoof a non-loopback client → 11th request returns 429 with
    Retry-After header."""
    monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "enforce")
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "10")

    # Spoof a non-loopback client IP by stubbing the helper the middleware
    # uses to read the client host. (The TestClient's transport always
    # presents `testclient`; this is the cleanest seam.)
    from reachy_subconscious_expression_app.webui import rate_limit as rl
    monkeypatch.setattr(rl, "client_ip", lambda req: "192.168.1.123")

    for i in range(10):
        r = _post_notify(client, "ha")
        assert r.status_code == 200, f"req {i+1} should pass: {r.text}"
    r = _post_notify(client, "ha")
    assert r.status_code == 429, r.text
    body = r.json()
    assert body["ok"] is False
    assert "rate limited" in body["error"]
    assert "source=ha" in body["error"]
    assert "ip=192.168.1.123" in body["error"]
    assert body["hint"].startswith("Burst your sends")
    # Retry-After header in seconds.
    retry = r.headers.get("retry-after")
    assert retry is not None
    assert int(retry) >= 1


def test_enforce_mode_different_sources_independent(client, monkeypatch):
    """Two distinct sources from the same spoofed IP each get their own
    bucket — burst 10 of one + 10 of another all pass."""
    monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "enforce")
    monkeypatch.setenv("REACHY_NOTIFY_RATE_LIMIT_PER_MIN", "10")
    from reachy_subconscious_expression_app.webui import rate_limit as rl
    monkeypatch.setattr(rl, "client_ip", lambda req: "192.168.1.123")

    for _ in range(10):
        assert _post_notify(client, "ha").status_code == 200
    for _ in range(10):
        assert _post_notify(client, "agent").status_code == 200

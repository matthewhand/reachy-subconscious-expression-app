"""Issue #111 — motors-off daemon control rate + idle WebRTC encoder.

Only a supported daemon API/config may be used. Vendor package is never
patched. When no knob exists, the helpers document that and leave the
daemon alone.
"""

from __future__ import annotations

import json
from pathlib import Path

from reachy_subconscious_expression_app.core import daemon_idle


def test_expected_savings_are_documented():
    s = daemon_idle.EXPECTED_SAVINGS
    assert s["wake_words"]["cores"] == 0.27
    assert s["control_rate"]["cores"] == 0.32
    assert s["rtsp"]["cores"] == 0.14
    assert s["idle_encoder"]["cores"] == 0.29
    for item in s.values():
        assert "needs_daemon_restart" in item


def test_probe_control_rate_is_unsupported_on_stock_daemon(monkeypatch):
    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "http://127.0.0.1:1")
    r = daemon_idle.probe_control_rate()
    assert r["supported"] is False
    assert r["applied"] is False
    assert "supported" in r["reason"].lower() or "knob" in r["reason"].lower()
    assert r.get("endpoint") in (None, "")


def test_apply_idle_rate_uses_supported_openapi_path(monkeypatch):
    hits: list[str] = []

    class _Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status = status

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=1.0):
        url = req if isinstance(req, str) else getattr(req, "full_url", "")
        hits.append(str(url))
        if url.endswith("/openapi.json"):
            body = json.dumps({
                "paths": {
                    "/api/motors/set_control_frequency": {"post": {}},
                }
            }).encode()
            return _Resp(body)
        return _Resp(b'{"ok": true}')

    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "http://daemon.test")
    monkeypatch.setattr(daemon_idle.urllib.request, "urlopen", fake_urlopen)
    r = daemon_idle.apply_idle_control_rate()
    assert r["supported"] is True
    assert r["applied"] is True
    assert r["hz"] == daemon_idle.IDLE_CONTROL_HZ
    assert any("set_control_frequency" in u for u in hits)


def test_restore_control_rate_posts_full_hz(monkeypatch):
    posted: list[str] = []

    class _Resp:
        def __init__(self, payload=b"{}"):
            self._payload = payload
            self.status = 200

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=1.0):
        url = req if isinstance(req, str) else getattr(req, "full_url", "")
        posted.append(str(url))
        if url.endswith("/openapi.json"):
            return _Resp(json.dumps({
                "paths": {"/api/motors/set_control_frequency": {"post": {}}}
            }).encode())
        return _Resp(b'{"ok": true}')

    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "http://daemon.test")
    monkeypatch.setattr(daemon_idle.urllib.request, "urlopen", fake_urlopen)
    r = daemon_idle.restore_control_rate()
    assert r["applied"] is True
    assert r["hz"] == daemon_idle.FULL_CONTROL_HZ


def test_pause_encoder_never_calls_media_release(monkeypatch):
    hits: list[str] = []

    class _Resp:
        def __init__(self, payload=b"{}"):
            self._payload = payload
            self.status = 200

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=1.0):
        url = req if isinstance(req, str) else getattr(req, "full_url", "")
        hits.append(str(url))
        if url.endswith("/openapi.json"):
            return _Resp(json.dumps({
                "paths": {
                    "/api/media/release": {"post": {}},
                    "/api/media/acquire": {"post": {}},
                }
            }).encode())
        raise AssertionError(f"must not call {url}")

    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "http://daemon.test")
    monkeypatch.setattr(daemon_idle.urllib.request, "urlopen", fake_urlopen)
    r = daemon_idle.pause_idle_encoder()
    assert r["applied"] is False
    assert r["supported"] is False
    assert not any("media/release" in u for u in hits)
    assert "camera" in r["reason"].lower() or "wave" in r["reason"].lower()


def test_vendor_package_is_not_patched():
    """Never ship a local edit of reachy_mini — issue #111 forbids it."""
    root = Path(__file__).resolve().parents[3]
    vendor_hits = list(root.glob("**/reachy_mini/**/*.py"))
    vendor_hits = [p for p in vendor_hits if "site-packages" not in str(p)
                   and ".egg" not in str(p)]
    assert vendor_hits == []

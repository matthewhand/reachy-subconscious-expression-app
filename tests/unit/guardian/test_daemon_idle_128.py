"""Issue #128 — no speculative daemon control-rate probe.

The guardian must not GET /openapi.json looking for a hypothetical
control-frequency knob, and must not POST a rate, on Statue, Sleep or wake.
"""

from __future__ import annotations

import importlib
import inspect
import threading
import urllib.request
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian


def test_daemon_idle_module_is_gone():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(
            "reachy_subconscious_expression_app.core.daemon_idle"
        )


def test_statue_sleep_wake_never_probe_openapi_or_post_rate(monkeypatch):
    hits: list[str] = []

    def fake_urlopen(req, timeout=1.0):
        url = req if isinstance(req, str) else getattr(req, "full_url", str(req))
        hits.append(str(url))
        raise OSError("no daemon")

    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "http://daemon.test")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    g = Guardian.__new__(Guardian)
    g._statue = True
    g._subconscious = SimpleNamespace(
        motors_resting=True,
        request_energize=lambda: None,
    )
    g._sleeping = lambda: False
    g._motor_estop = SimpleNamespace(is_set=lambda: False)
    g._stop = SimpleNamespace(is_set=lambda: False)

    if hasattr(g, "_reconcile_idle_cpu"):
        g._reconcile_idle_cpu()

    g._statue = False
    g._sleeping = lambda: True
    if hasattr(g, "_reconcile_idle_cpu"):
        g._reconcile_idle_cpu()

    assert g._ensure_motors_energized("wake") is True

    probed = [u for u in hits if "openapi.json" in u]
    rate = [u for u in hits if any(
        m in u.lower()
        for m in ("control_frequency", "loop_frequency", "telemetry_rate")
    )]
    assert probed == [], probed
    assert rate == [], rate


def test_reconcile_idle_cpu_is_gone_from_guardian_and_poll_loop():
    """The ~1 s request tick used to GET /openapi.json via this call."""
    assert not hasattr(Guardian, "_reconcile_idle_cpu")
    src = inspect.getsource(Guardian._request_poll_loop)
    assert "_reconcile_idle_cpu" not in src
    assert "daemon_idle" not in src


def test_poll_tick_never_fetches_openapi(tmp_path, monkeypatch):
    hits: list[str] = []
    idle_calls = []

    def fake_urlopen(req, timeout=1.0):
        url = req if isinstance(req, str) else getattr(req, "full_url", str(req))
        hits.append(str(url))
        raise OSError("no daemon")

    qfile = tmp_path / "guardian-request.txt"
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(qfile))
    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "http://daemon.test")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    lc.write_guardian_request("wake", path=qfile)

    class _Tick:
        def __init__(self):
            self._stop = threading.Event()
            self.REQUEST_POLL_FAST_S = 0.01

        def _enforce_conversation_active_only(self):
            return None

        def _reconcile_statue(self):
            return None

        def _reconcile_wake_word_sleep_only(self):
            return None

        def _reconcile_camera_stream(self):
            return None

        def _reconcile_idle_cpu(self):
            idle_calls.append(1)

        def _reconcile_urgent_notify_wake(self):
            return None

        def _drop_reenable_after_kill(self, verbs, **_kw):
            return verbs

        def _handle_request_verb(self, action, reason, arg=None):
            self._stop.set()

    h = _Tick()
    t = threading.Thread(target=Guardian._request_poll_loop, args=(h,))
    t.start()
    t.join(5)
    assert not t.is_alive()
    assert idle_calls == []
    assert [u for u in hits if "openapi.json" in u] == []

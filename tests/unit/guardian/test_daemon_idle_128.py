"""Issue #128 — no speculative daemon control-rate probe.

The guardian must not GET /openapi.json looking for a hypothetical
control-frequency knob, and must not POST a rate, on Statue, Sleep or wake.
"""

from __future__ import annotations

import importlib
import urllib.request
from types import SimpleNamespace

import pytest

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

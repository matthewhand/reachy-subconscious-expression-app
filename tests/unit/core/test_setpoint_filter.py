"""Motor-whine fix: setpoint deadband, EMA smoothing, rate cap and limit clamp
(core/setpoint_filter) — pure, no motors."""

from __future__ import annotations

import math

import pytest

from reachy_subconscious_expression_app.core import setpoint_filter as spf
from reachy_subconscious_expression_app.subconscious import sdk_limits


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in (spf.DEADBAND_ENV, spf.EMA_ALPHA_ENV, spf.MIN_INTERVAL_ENV,
              spf.LIMIT_MARGIN_ENV):
        monkeypatch.delenv(k, raising=False)


# ---- deadband -------------------------------------------------------------

def test_deadband_defaults_and_skips_tiny_changes():
    assert spf.deadband_deg() == pytest.approx(0.5)
    assert not spf.exceeds_deadband((10.0, 5.0), (10.2, 5.3))    # < 0.5 on both
    assert spf.exceeds_deadband((10.0, 5.0), (10.0, 5.6))        # one axis moved
    assert spf.exceeds_deadband((1.0,), None)                    # nothing sent yet
    assert spf.exceeds_deadband((1.0, 2.0), (1.0,))              # shape mismatch


def test_deadband_env_override_and_garbage(monkeypatch):
    monkeypatch.setenv(spf.DEADBAND_ENV, "2")
    assert not spf.exceeds_deadband((0.0,), (1.5,))
    monkeypatch.setenv(spf.DEADBAND_ENV, "nope")
    assert spf.deadband_deg() == spf.DEFAULT_DEADBAND_DEG
    monkeypatch.setenv(spf.DEADBAND_ENV, "-3")
    assert spf.deadband_deg() == 0.0                              # floored


# ---- EMA ------------------------------------------------------------------

def test_ema_seeds_then_smooths_jitter():
    e = spf.Ema(alpha=0.5)
    assert e.update(10.0) == 10.0                                 # first sample seeds
    vals = [e.update(10.0 + (1.0 if i % 2 else -1.0)) for i in range(20)]
    # +/-1 deg alternating jitter is attenuated to well under +/-1 deg.
    assert max(abs(v - 10.0) for v in vals[5:]) < 0.5
    e.reset()
    assert e.value is None


def test_ema_converges_to_a_step():
    e = spf.Ema(alpha=0.5)
    e.update(0.0)
    for _ in range(12):
        v = e.update(20.0)
    assert v == pytest.approx(20.0, abs=0.01)


def test_ema_alpha_env_clamped(monkeypatch):
    monkeypatch.setenv(spf.EMA_ALPHA_ENV, "0")
    assert spf.ema_alpha() == pytest.approx(0.05)                # never frozen
    monkeypatch.setenv(spf.EMA_ALPHA_ENV, "1")
    e = spf.Ema()
    e.update(0.0)
    assert e.update(7.0) == 7.0                                   # alpha 1 = off


# ---- rate cap -------------------------------------------------------------

def test_rate_limiter_caps_command_rate():
    r = spf.RateLimiter(min_interval=0.5)
    sent = []
    t = 0.0
    while t < 5.0:                       # a 10 Hz caller ...
        if r.ready(t):
            r.mark(t)
            sent.append(t)
        t = round(t + 0.1, 3)
    assert len(sent) == 10               # ... is held to 2 Hz
    assert all(b - a >= 0.5 - 1e-9 for a, b in zip(sent, sent[1:]))


def test_rate_limiter_default_from_env(monkeypatch):
    assert spf.RateLimiter().min_interval == pytest.approx(0.5)
    monkeypatch.setenv(spf.MIN_INTERVAL_ENV, "0.1")
    assert spf.RateLimiter().min_interval == pytest.approx(0.1)


# ---- clamp ----------------------------------------------------------------

def test_clamp_keeps_margin_from_limits():
    m = 5.0
    p = spf.clamp_away_from_limits(179.0, 179.0, -40.0, margin=m)
    assert p.clamped
    assert p.body_yaw == pytest.approx(sdk_limits.BODY_YAW_MAX - m)
    assert p.head_pitch == pytest.approx(sdk_limits.HEAD_PITCH_MIN + m)
    p = spf.clamp_away_from_limits(0.0, 80.0, 0.0, margin=m)     # cable-strain delta
    assert p.head_yaw == pytest.approx(sdk_limits.BODY_HEAD_YAW_DELTA_MAX - m)


def test_clamp_is_a_noop_inside_limits():
    p = spf.clamp_away_from_limits(31.4, 51.4, -11.2)
    assert not p.clamped
    assert (p.body_yaw, p.head_yaw, p.head_pitch) == (31.4, 51.4, -11.2)


def test_clamp_margin_env(monkeypatch):
    monkeypatch.setenv(spf.LIMIT_MARGIN_ENV, "10")
    p = spf.clamp_away_from_limits(0.0, 0.0, 40.0)
    assert p.head_pitch == pytest.approx(sdk_limits.HEAD_PITCH_MAX - 10)
    assert not math.isnan(p.body_yaw)

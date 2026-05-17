"""Test-wide defaults.

The WebUI has a few env-gated security middlewares (M49.8 rate-limit
and M49.9 CORS + Content-Type enforcement) that default to a
production-safe mode. That would break the 800+ tests which fire
hundreds of requests at the in-process TestClient, so we flip them to
"off" / "empty" here, in the project-root conftest, so every test
gets the same baseline. Individual test files that want to exercise
enforcement opt in by monkeypatching the env vars.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_security_middleware_by_default(monkeypatch):
    """Default the security knobs to "off" for every test.

    Why autouse and not session-level: the rate-limit + CORS modules
    re-read env on each request, so any test that bumps these env vars
    inside its body would leak into the next test if we set them once
    at session start. Per-test monkeypatch gives clean isolation.

    Tests that want enforcement opt in by re-monkeypatching, e.g.:

        def test_429(monkeypatch):
            monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "enforce")
            ...
    """
    monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "off")
    monkeypatch.setenv("REACHY_CORS_ORIGINS", "")

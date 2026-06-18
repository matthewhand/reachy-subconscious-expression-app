"""The integration registry — the single list the WebUI tab renders from.

A new integration adds ONE :func:`register` call (Slack does this at the bottom
of :mod:`slack`); the tab, the dispatcher fan-out and the status rows then pick
it up with zero further changes. The registry is process-global and ordered by
registration; :func:`all_integrations` returns the live instances and
:func:`get` looks one up by ``key``.

Integrations are registered as *instances* (they're stateless w.r.t. config —
all state lives in the .env / file-backed config they read at call time), so a
single shared instance per integration is correct and cheap.
"""

from __future__ import annotations

import logging
import threading

from .base import Integration

log = logging.getLogger("integrations.registry")

_LOCK = threading.Lock()
_REGISTRY: "dict[str, Integration]" = {}


def register(integration: Integration) -> Integration:
    """Register one integration instance (idempotent by ``key``).

    Re-registering the same key replaces the prior instance (handy for tests
    that swap in a fake). Returns the registered instance for convenience.
    """
    key = getattr(integration, "key", "") or ""
    if not key:
        raise ValueError("integration must define a non-empty 'key'")
    with _LOCK:
        _REGISTRY[key] = integration
    return integration


def all_integrations() -> list[Integration]:
    """Every registered integration, in registration order."""
    with _LOCK:
        return list(_REGISTRY.values())


def get(key: str) -> Integration | None:
    """Look up one integration by ``key`` (None if absent)."""
    with _LOCK:
        return _REGISTRY.get(key)


def enabled_integrations() -> list[Integration]:
    """Integrations that are BOTH configured and enabled — the dispatcher's
    fan-out set. Each predicate is wrapped so a misbehaving integration can't
    break the whole list."""
    out: list[Integration] = []
    for integ in all_integrations():
        try:
            if integ.is_configured() and integ.is_enabled():
                out.append(integ)
        except Exception:  # noqa: BLE001 — a broken predicate must not wedge fan-out
            log.debug("integration %r predicate raised (skipping)",
                      getattr(integ, "key", "?"), exc_info=True)
    return out


def status_rows() -> list[dict]:
    """Every integration's :meth:`Integration.status` row for the tab. Best-
    effort per row so one broken integration still renders the rest."""
    rows: list[dict] = []
    for integ in all_integrations():
        try:
            rows.append(integ.status())
        except Exception:  # noqa: BLE001
            log.debug("integration %r status() raised", getattr(integ, "key", "?"),
                      exc_info=True)
            rows.append({
                "key": getattr(integ, "key", "?"),
                "display_name": getattr(integ, "display_name", "?"),
                "configured": False, "enabled": False, "healthy": False,
                "severity": "unusable", "detail": "status() error",
            })
    return rows


# --- self-registration --------------------------------------------------
#
# Importing this module pulls in every built-in integration so a bare
# ``import registry`` populates the table. Slack registers itself at import
# time (see the bottom of slack.py). Future integrations append their import
# here. Kept at the bottom to avoid an import cycle (slack imports base only).

from . import slack as _slack  # noqa: E402,F401  (import side-effect: self-register)
from . import ftp as _ftp  # noqa: E402,F401  (M96 — import side-effect: self-register)

"""Live template policy: enforces simple pages stay simple.

Delegates to live_page_contract.check for the single source of truth.
"""
from __future__ import annotations

from typing import List

try:
    from . import live_page_contract as _contract
except Exception:
    _contract = None

# Populated by server after NAV_GROUPS definition (no fallback list in source)
SIMPLE_LIVE_SLUGS = set()

STRUCTURAL_FORBIDDEN: List[str] = getattr(_contract, "STRUCTURAL_FORBIDDEN", []) if _contract else []

def violations(slug: str, text: str) -> List[str]:
    """Return list of violation descriptions. Delegates to contract.
    Always checks behavior even if not in SIMPLE_LIVE_SLUGS (for gate enforcement)."""
    if slug not in SIMPLE_LIVE_SLUGS and slug != "behavior":
        return []
    if _contract:
        return _contract.check(slug, text)
    # fallback (should not happen)
    return ["no contract module"]

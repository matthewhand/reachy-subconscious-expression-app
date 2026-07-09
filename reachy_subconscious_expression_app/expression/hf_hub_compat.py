"""Shim older ``huggingface_hub`` for newer ``reachy_mini`` imports.

``reachy_mini.motion.recorded_move`` (SDK ≥1.8) does::

    from huggingface_hub.errors import LocalEntryNotFoundError

but ``huggingface_hub`` 0.24.x (common in apps_venv) only exposes
``LocalTokenNotFoundError`` / generic errors — so the entire emotion library
import fails and the registry is empty.

Call :func:`ensure_local_entry_not_found` once before importing
``RecordedMoves``. Idempotent and safe on hubs that already define the name.
"""

from __future__ import annotations

import logging

log = logging.getLogger("hf_hub_compat")
_applied = False


def ensure_local_entry_not_found() -> None:
    """Install ``LocalEntryNotFoundError`` on ``huggingface_hub.errors`` if missing."""
    global _applied
    if _applied:
        return
    try:
        import huggingface_hub.errors as hfe
    except Exception:
        log.debug("huggingface_hub.errors unavailable", exc_info=True)
        _applied = True
        return
    if getattr(hfe, "LocalEntryNotFoundError", None) is not None:
        _applied = True
        return
    # Prefer a real hub base class when present so isinstance checks still work.
    base = getattr(hfe, "EntryNotFoundError", None)
    if base is None:
        base = getattr(hfe, "HFValidationError", Exception)

    class LocalEntryNotFoundError(base):  # type: ignore[misc,valid-type]
        """Compat stand-in for hubs that lack this symbol (e.g. 0.24.x)."""

    hfe.LocalEntryNotFoundError = LocalEntryNotFoundError  # type: ignore[attr-defined]
    # Also expose on the package root if someone imports from there.
    try:
        import huggingface_hub as hub
        if not hasattr(hub, "LocalEntryNotFoundError"):
            hub.LocalEntryNotFoundError = LocalEntryNotFoundError  # type: ignore[attr-defined]
    except Exception:
        pass
    log.info(
        "hf_hub_compat: installed LocalEntryNotFoundError on huggingface_hub.errors "
        "(hub version lacks the symbol required by reachy_mini RecordedMoves)"
    )
    _applied = True

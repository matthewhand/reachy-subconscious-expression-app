"""huggingface_hub / reachy_mini LocalEntryNotFoundError compat shim."""

from __future__ import annotations

import huggingface_hub.errors as hfe
import pytest


def test_ensure_installs_missing_symbol(monkeypatch):
    # Simulate an older hub that lacks the symbol.
    had = getattr(hfe, "LocalEntryNotFoundError", None)
    if had is not None:
        monkeypatch.delattr(hfe, "LocalEntryNotFoundError", raising=False)

    import reachy_subconscious_expression_app.expression.hf_hub_compat as compat
    # Reset module-level guard so the shim re-runs.
    monkeypatch.setattr(compat, "_applied", False)
    compat.ensure_local_entry_not_found()
    assert getattr(hfe, "LocalEntryNotFoundError", None) is not None
    # Idempotent
    compat.ensure_local_entry_not_found()
    # Must be importable the way reachy_mini does it
    from huggingface_hub.errors import LocalEntryNotFoundError  # noqa: F401


def test_recorded_moves_imports_after_shim():
    from reachy_subconscious_expression_app.expression.hf_hub_compat import (
        ensure_local_entry_not_found,
    )
    ensure_local_entry_not_found()
    from reachy_mini.motion.recorded_move import RecordedMoves  # noqa: F401

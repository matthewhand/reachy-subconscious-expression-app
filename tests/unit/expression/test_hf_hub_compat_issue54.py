"""Issue #54 — the shim must alias the LocalEntryNotFoundError the hub really
raises (hub 0.24.x keeps it in huggingface_hub.utils), not invent a class."""

from __future__ import annotations

import sys
import types

from reachy_subconscious_expression_app.expression import hf_hub_compat


def test_shim_aliases_real_utils_class(monkeypatch):
    class EntryNotFoundError(Exception):
        pass

    class RealLocalEntryNotFoundError(EntryNotFoundError):
        pass

    hub = types.ModuleType("huggingface_hub")
    errors = types.ModuleType("huggingface_hub.errors")
    errors.EntryNotFoundError = EntryNotFoundError
    utils = types.ModuleType("huggingface_hub.utils")
    utils.LocalEntryNotFoundError = RealLocalEntryNotFoundError
    hub.errors, hub.utils = errors, utils
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", errors)
    monkeypatch.setitem(sys.modules, "huggingface_hub.utils", utils)
    monkeypatch.setattr(hf_hub_compat, "_applied", False)

    hf_hub_compat.ensure_local_entry_not_found()

    assert errors.LocalEntryNotFoundError is RealLocalEntryNotFoundError
    # what RecordedMoves' except-clause now catches == what the hub raises
    try:
        raise RealLocalEntryNotFoundError("cache miss")
    except errors.LocalEntryNotFoundError:
        pass


def test_shim_noop_when_present():
    import huggingface_hub.errors as e
    before = e.LocalEntryNotFoundError
    hf_hub_compat.ensure_local_entry_not_found()
    assert e.LocalEntryNotFoundError is before

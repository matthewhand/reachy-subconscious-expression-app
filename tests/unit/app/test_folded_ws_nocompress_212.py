"""#212: the production entry is FoldedApp.run (not SubconsciousService.run),
so REACHY_SDK_WS_NO_COMPRESSION must be applied there, before ReachyMini()."""

from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app import folded_app
from reachy_subconscious_expression_app.core import sdk_ws_options

from test_folded_app import _FakeGuardian, _FakeReachyMini, _patch_common


def _setup(monkeypatch, events):
    # reachy_mini may be absent on dev hosts: provide a stand-in module so
    # these tests always run (the real SDK shape is pinned in the #211 test).
    if "reachy_mini" not in sys.modules:
        try:
            import reachy_mini  # noqa: F401
        except ImportError:
            fake = types.ModuleType("reachy_mini")
            fake.ReachyMini = None
            monkeypatch.setitem(sys.modules, "reachy_mini", fake)
    _patch_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)
    monkeypatch.setattr(folded_app, "ensure_media_acquired", lambda: None)

    class _Rec(_FakeReachyMini):
        def __init__(self, *a, **k):
            events.append("construct")
            super().__init__(*a, **k)

    import reachy_mini
    monkeypatch.setattr(reachy_mini, "ReachyMini", _Rec)


def test_folded_run_installs_shim_before_constructing(monkeypatch):
    events = []
    _setup(monkeypatch, events)
    monkeypatch.setattr(sdk_ws_options, "install_from_env",
                        lambda *a: events.append("install") or True)
    assert folded_app.FoldedApp().run() == 0
    assert events == ["install", "construct"]


def test_folded_run_bad_flag_fails_loudly(monkeypatch):
    events = []
    _setup(monkeypatch, events)
    monkeypatch.setenv(sdk_ws_options.ENV, "yes")
    with pytest.raises(ValueError):
        folded_app.FoldedApp().run()
    assert events == []

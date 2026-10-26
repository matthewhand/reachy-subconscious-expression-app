"""#211: optional app-side switch that stops the SDK ws client asking for
permessage-deflate (py-spy: ~110-160 samples per chat in decompression).
The installed reachy_mini package is never edited: only the ``ws_sync`` name
inside ``reachy_mini.io.ws_client`` is shadowed by a shim, so other users of
websockets.sync.client in the process are unaffected."""

from __future__ import annotations

import types

import pytest

from reachy_subconscious_expression_app.core import sdk_ws_options as o


def _fake_ws_client():
    calls = []

    def connect(uri, **kw):
        calls.append((uri, kw))
        return "conn"

    real = types.SimpleNamespace(connect=connect, ClientConnection=object)
    return types.SimpleNamespace(ws_sync=real), real, calls


@pytest.mark.parametrize("raw,want", [(None, False), ("", False), ("0", False), ("1", True)])
def test_flag_defaults_off(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(o.ENV, raising=False)
    else:
        monkeypatch.setenv(o.ENV, raw)
    assert o.enabled() is want


def test_bad_flag_raises(monkeypatch):
    monkeypatch.setenv(o.ENV, "true")
    with pytest.raises(ValueError):
        o.enabled()


def test_install_disables_compression_only_in_ws_client():
    mod, real, calls = _fake_ws_client()
    o.install(mod)
    assert mod.ws_sync.connect("ws://x/") == "conn"
    assert calls == [("ws://x/", {"compression": None})]
    assert mod.ws_sync.ClientConnection is object  # other names delegate
    assert real.connect is not mod.ws_sync.connect  # real module untouched
    o.install(mod)  # idempotent: no double wrap
    mod.ws_sync.connect("ws://y/")
    assert calls[-1] == ("ws://y/", {"compression": None})


def test_install_without_ws_sync_fails_loudly():
    with pytest.raises(AttributeError):
        o.install(types.SimpleNamespace())


def test_install_from_env_is_noop_when_off(monkeypatch):
    monkeypatch.delenv(o.ENV, raising=False)
    mod, real, _ = _fake_ws_client()
    assert o.install_from_env(mod) is False
    assert mod.ws_sync is real


def test_install_from_env_when_on(monkeypatch):
    monkeypatch.setenv(o.ENV, "1")
    mod, real, calls = _fake_ws_client()
    assert o.install_from_env(mod) is True
    mod.ws_sync.connect("ws://z/")
    assert calls == [("ws://z/", {"compression": None})]


def test_real_sdk_shape_if_installed():
    ws_client = pytest.importorskip("reachy_mini.io.ws_client")
    import inspect
    assert hasattr(ws_client, "ws_sync")
    assert "compression" in inspect.signature(ws_client.ws_sync.connect).parameters

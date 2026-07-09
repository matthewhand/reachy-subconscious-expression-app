"""Optional TTS package manager — status, install/uninstall (pip mocked)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import reachy_subconscious_expression_app.tts.packages as pkgs


@pytest.fixture(autouse=True)
def _no_real_pip(monkeypatch):
    """Refuse accidental real pip in this module unless a test opts in."""
    def _boom(*a, **k):
        raise AssertionError("real pip invoked — test must mock _pip_cmd")
    monkeypatch.setattr(pkgs, "_pip_cmd", _boom)


def test_known_engines():
    assert set(pkgs.known_engine_ids()) == {"piper", "supertonic"}


def test_status_for_unknown_returns_none():
    assert pkgs.status_for("espeak") is None
    assert pkgs.status_for("network") is None


def test_status_reflects_importability(monkeypatch, tmp_path):
    monkeypatch.setattr(pkgs, "is_importable", lambda name: name == "piper")
    monkeypatch.setattr(pkgs, "_dist_size_bytes", lambda n: 1_000_000 if n == "piper-tts" else 0)
    monkeypatch.setattr(pkgs, "model_cache_paths",
                        lambda eid: [tmp_path / "models"] if eid == "piper" else [])
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "v.onnx").write_bytes(b"x" * 2048)

    st = pkgs.status_for("piper")
    assert st is not None
    assert st.installed is True
    assert st.package_bytes == 1_000_000
    assert st.model_cache_bytes == 2048
    assert st.total_bytes == 1_000_000 + 2048
    assert "MB" in st.package_human or "KB" in st.package_human

    st2 = pkgs.status_for("supertonic")
    assert st2 is not None
    assert st2.installed is False


def test_install_unknown_raises():
    with pytest.raises(pkgs.PackageError, match="unknown"):
        pkgs.install("espeak")


def test_install_success(monkeypatch):
    calls = []

    def fake_pip(*args, **kw):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(pkgs, "_pip_cmd", fake_pip)
    monkeypatch.setattr(pkgs, "is_importable", lambda name: True)
    monkeypatch.setattr(pkgs, "_dist_size_bytes", lambda n: 100)
    monkeypatch.setattr(pkgs, "_purge_import", lambda n: None)
    monkeypatch.setattr(pkgs, "_purge_engine_runtime_caches", lambda e: None)
    monkeypatch.setattr(pkgs, "model_cache_paths", lambda eid: [])

    out = pkgs.install("piper")
    assert out["ok"] is True
    assert out["engine_id"] == "piper"
    assert out["status"]["installed"] is True
    assert calls and calls[0][0] == "install"


def test_install_pip_failure(monkeypatch):
    monkeypatch.setattr(
        pkgs, "_pip_cmd",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="no space left"),
    )
    with pytest.raises(pkgs.PackageError, match="pip install failed"):
        pkgs.install("supertonic")


def test_install_import_still_fails(monkeypatch):
    monkeypatch.setattr(
        pkgs, "_pip_cmd",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    monkeypatch.setattr(pkgs, "is_importable", lambda name: False)
    monkeypatch.setattr(pkgs, "_purge_import", lambda n: None)
    monkeypatch.setattr(pkgs, "_purge_engine_runtime_caches", lambda e: None)
    with pytest.raises(pkgs.PackageError, match="import"):
        pkgs.install("piper")


def test_uninstall_clears_models(monkeypatch, tmp_path):
    cache = tmp_path / "piper-models"
    cache.mkdir()
    blob = cache / "x.onnx"
    blob.write_bytes(b"z" * 4096)

    monkeypatch.setattr(
        pkgs, "_pip_cmd",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="uninstalled", stderr=""),
    )
    monkeypatch.setattr(pkgs, "model_cache_paths", lambda eid: [cache])
    monkeypatch.setattr(pkgs, "is_importable", lambda name: False)
    monkeypatch.setattr(pkgs, "_dist_size_bytes", lambda n: 0)
    monkeypatch.setattr(pkgs, "_purge_import", lambda n: None)
    monkeypatch.setattr(pkgs, "_purge_engine_runtime_caches", lambda e: None)

    out = pkgs.uninstall("piper", clear_models=True)
    assert out["ok"] is True
    assert out["models_freed_bytes"] == 4096
    assert not cache.exists()


def test_uninstall_keeps_models_when_requested(monkeypatch, tmp_path):
    cache = tmp_path / "keep"
    cache.mkdir()
    (cache / "m").write_bytes(b"abc")
    monkeypatch.setattr(
        pkgs, "_pip_cmd",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(pkgs, "model_cache_paths", lambda eid: [cache])
    monkeypatch.setattr(pkgs, "is_importable", lambda name: False)
    monkeypatch.setattr(pkgs, "_dist_size_bytes", lambda n: 0)
    monkeypatch.setattr(pkgs, "_purge_import", lambda n: None)
    monkeypatch.setattr(pkgs, "_purge_engine_runtime_caches", lambda e: None)

    out = pkgs.uninstall("supertonic", clear_models=False)
    assert out["models_freed_bytes"] == 0
    assert cache.exists()


def test_human_sizes():
    assert pkgs._human(0) == "0 B"
    assert pkgs._human(500) == "500 B"
    assert "KB" in pkgs._human(2048)
    assert "MB" in pkgs._human(5_000_000)

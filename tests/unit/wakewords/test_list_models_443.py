"""#443 — wakeword registry list_models contract."""

from __future__ import annotations

from pathlib import Path

from reachy_subconscious_expression_app.wakewords import registry


def test_list_models_missing_dir_empty(tmp_path):
    assert registry.list_models(models_dir=tmp_path / "nope") == {}


def test_list_models_discovers_pair(tmp_path):
    (tmp_path / "okay_nabu.json").write_text("{}")
    (tmp_path / "okay_nabu.tflite").write_bytes(b"x")
    models = registry.list_models(models_dir=tmp_path)
    assert "okay_nabu" in models
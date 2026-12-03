"""#464 — stop model flagged is_stop_word in list_models."""

from __future__ import annotations

from reachy_subconscious_expression_app.wakewords import registry


def test_stop_flag(tmp_path):
    (tmp_path / "stop.json").write_text("{}")
    (tmp_path / "stop.tflite").write_bytes(b"x")
    (tmp_path / "okay_nabu.json").write_text("{}")
    (tmp_path / "okay_nabu.tflite").write_bytes(b"x")
    models = registry.list_models(models_dir=tmp_path)
    assert models["stop"].is_stop_word is True
    assert models["okay_nabu"].is_stop_word is False
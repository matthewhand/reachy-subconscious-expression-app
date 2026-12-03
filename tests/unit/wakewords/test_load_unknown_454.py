"""#454 — wakeword registry.load raises on unknown model."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.wakewords import registry


def test_load_unknown_raises(tmp_path):
    with pytest.raises(ValueError):
        registry.load("nope_xyz", models_dir=tmp_path)
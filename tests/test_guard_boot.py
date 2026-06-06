"""Guard-on-boot flag — default OFF, persistent on/off file."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.guard import boot


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")


def test_default_off_when_missing():
    assert boot.enabled() is False


def test_set_enabled_roundtrip():
    boot.set_enabled(True)
    assert boot.enabled() is True
    assert boot.GUARD_ON_BOOT_FILE.read_text().strip() == "on"
    boot.set_enabled(False)
    assert boot.enabled() is False
    assert boot.GUARD_ON_BOOT_FILE.read_text().strip() == "off"


def test_garbage_is_off():
    boot.GUARD_ON_BOOT_FILE.write_text("banana")
    assert boot.enabled() is False


def test_on_synonyms():
    for v in ("on", "1", "true", "yes", "ON"):
        boot.GUARD_ON_BOOT_FILE.write_text(v)
        assert boot.enabled() is True

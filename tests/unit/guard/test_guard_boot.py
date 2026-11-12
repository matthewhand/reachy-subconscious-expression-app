"""On-boot mode — disabled/sleep/statue/awake/guard, persistent single-word
file.

Default ``statue`` (issue #48). Legacy boolean on/off files migrate transparently on read.
``enabled()``/``set_enabled()`` are kept as a guard-only back-compat shim.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.guard import boot


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")


# ---- tri-state mode() / set_mode() -----------------------------------------

def test_default_mode_is_statue_when_missing():
    # Issue #48: a fresh boot stands still and waits for a wave / wake-word
    # (no auto chat).
    assert boot.mode() == "statue"
    assert boot.DEFAULT_MODE == "statue"
    assert "statue" in boot.VALID_MODES


@pytest.mark.parametrize("m", ["disabled", "sleep", "statue", "awake", "guard"])
def test_set_mode_roundtrip(m):
    boot.set_mode(m)
    assert boot.mode() == m
    assert boot.GUARD_ON_BOOT_FILE.read_text().strip() == m


def test_set_mode_normalises_case_and_space():
    boot.set_mode("  GUARD ")
    assert boot.mode() == "guard"


def test_set_mode_rejects_unknown():
    with pytest.raises(ValueError):
        boot.set_mode("banana")


def test_garbage_file_is_default_statue():
    boot.GUARD_ON_BOOT_FILE.write_text("banana")
    assert boot.mode() == "statue"


def test_explicit_disabled_stays_disabled():
    boot.GUARD_ON_BOOT_FILE.write_text("disabled")
    assert boot.mode() == "disabled"


def test_explicit_awake_stays_awake():
    boot.GUARD_ON_BOOT_FILE.write_text("awake")
    assert boot.mode() == "awake"


# ---- legacy on/off migration ------------------------------------------------

@pytest.mark.parametrize("tok", ["on", "1", "true", "yes", "ON"])
def test_legacy_truthy_reads_as_guard(tok):
    boot.GUARD_ON_BOOT_FILE.write_text(tok)
    assert boot.mode() == "guard"
    assert boot.enabled() is True


def test_legacy_off_reads_as_awake():
    boot.GUARD_ON_BOOT_FILE.write_text("off")
    assert boot.mode() == "awake"
    assert boot.enabled() is False


# ---- enabled()/set_enabled() back-compat shim ------------------------------

def test_default_enabled_off_when_missing():
    assert boot.enabled() is False


def test_enabled_is_guard_mode():
    boot.set_mode("guard")
    assert boot.enabled() is True
    for m in ("awake", "sleep", "statue", "disabled"):
        boot.set_mode(m)
        assert boot.enabled() is False


def test_set_enabled_maps_to_guard_and_default():
    """Issue #56 (C14): off returns to the default (statue), not awake."""
    boot.set_enabled(True)
    assert boot.mode() == "guard"
    assert boot.GUARD_ON_BOOT_FILE.read_text().strip() == "guard"
    boot.set_enabled(False)
    assert boot.mode() == boot.DEFAULT_MODE == "statue"
    assert boot.GUARD_ON_BOOT_FILE.read_text().strip() == "statue"
    assert boot.enabled() is False


def test_set_enabled_false_keeps_a_non_guard_mode():
    boot.set_mode("sleep")
    boot.set_enabled(False)
    assert boot.mode() == "sleep"

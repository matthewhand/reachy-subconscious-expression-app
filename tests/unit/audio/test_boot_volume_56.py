"""Issue #56 (C12): service-start volume respects night + sleep lock."""

from __future__ import annotations

from datetime import datetime

import pytest

from reachy_subconscious_expression_app.audio import boot_volume, night_volume
from reachy_subconscious_expression_app.behaviours import sleep_lock


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "1")
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_START", "22:00")
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_END", "07:00")
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_PCT", "15")
    monkeypatch.delenv("REACHY_TTS_VOLUME_OPTOUT", raising=False)
    monkeypatch.setattr(night_volume, "_read_state_file", lambda: {})
    monkeypatch.setattr(sleep_lock, "is_locked", lambda: False)


def test_day_is_full_volume():
    assert boot_volume.target_percent(datetime(2026, 10, 6, 13, 0)) == 100


def test_night_uses_night_level():
    assert boot_volume.target_percent(datetime(2026, 10, 6, 23, 30)) == 15
    assert boot_volume.target_percent(datetime(2026, 10, 7, 3, 0)) == 15


def test_sleep_lock_leaves_mixer_alone(monkeypatch):
    monkeypatch.setattr(sleep_lock, "is_locked", lambda: True)
    assert boot_volume.target_percent(datetime(2026, 10, 6, 13, 0)) is None


def test_optout(monkeypatch):
    monkeypatch.setenv("REACHY_TTS_VOLUME_OPTOUT", "1")
    assert boot_volume.target_percent() is None


def test_main_always_exits_zero_and_applies(monkeypatch):
    seen = []

    class _Ctl:
        def set_percent(self, p):
            seen.append(p)
            return False

    monkeypatch.setattr(boot_volume, "target_percent", lambda now=None: 42)
    assert boot_volume.main([], controller=_Ctl()) == 0
    assert seen == [42]

    def _boom(now=None):
        raise RuntimeError("x")

    monkeypatch.setattr(boot_volume, "target_percent", _boom)
    assert boot_volume.main([], controller=_Ctl()) == 0

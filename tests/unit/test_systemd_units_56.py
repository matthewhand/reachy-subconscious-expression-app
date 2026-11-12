"""Issue #56 (C12): repo unit files — crash-loop bounds, ordering, volume."""

from __future__ import annotations

import configparser
from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[2] / "systemd"


def _unit(name):
    cp = configparser.ConfigParser(strict=False, interpolation=None,
                                   allow_no_value=True)
    cp.optionxform = str
    cp.read_string((UNITS / name).read_text())
    return cp


@pytest.mark.parametrize("name", [
    "reachy-subconscious-guardian.service",
    "reachy-subconscious-webui.service",
    "reachy-subconscious-body.service",
])
def test_crash_loops_are_bounded_and_network_online(name):
    u = _unit(name)
    assert int(u["Unit"]["StartLimitBurst"]) >= 1
    assert int(u["Unit"]["StartLimitIntervalSec"]) >= 60
    assert "network-online.target" in u["Unit"]["After"]
    assert "network-online.target" in u["Unit"]["Wants"]
    assert u["Service"]["Restart"] == "on-failure"


def test_guardian_does_not_restart_on_held_motor_lock():
    u = _unit("reachy-subconscious-guardian.service")
    assert "3" in u["Service"]["RestartPreventExitStatus"].split()
    assert "reachy-subconscious-body.service" in u["Unit"]["Conflicts"]


def test_guardian_has_no_unconditional_full_volume():
    text = (UNITS / "reachy-subconscious-guardian.service").read_text()
    pre = [ln for ln in text.splitlines() if ln.startswith("ExecStartPre=")]
    assert pre, "boot volume helper missing"
    assert not any("100%" in ln for ln in pre)
    assert any("audio.boot_volume" in ln for ln in pre)


def test_webui_does_not_restart_on_refused_start():
    u = _unit("reachy-subconscious-webui.service")
    assert "2" in u["Service"]["RestartPreventExitStatus"].split()

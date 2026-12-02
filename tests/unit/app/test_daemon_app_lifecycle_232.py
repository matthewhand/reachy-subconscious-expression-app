"""Issue #232 — offline, SDK-free proof that only one motor-owning launch mode runs.

These tests never import ``reachy_mini`` / ``main`` / ``folded_app`` (that would
re-introduce the hardware skip). They exercise the shared file lock directly and
assert the systemd/app wiring statically, so a double-start regression fails
closed on the off-robot gate.
"""

from __future__ import annotations

import configparser
import json
from io import BytesIO
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.core import motor_lock

REPO = Path(__file__).resolve().parents[3]
SYSTEMD = REPO / "systemd"
APP = "reachy_subconscious_expression_app"

STANDALONE_UNITS = (
    "reachy-subconscious-guardian.service",
    "reachy-subconscious-body.service",
    "reachy-subconscious-webui.service",
)
BOOT_UNIT = "reachy-subconscious-daemon-app-boot.service"


def _unit(name: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(
        strict=False, interpolation=None, allow_no_value=True
    )
    cp.optionxform = str
    cp.read_string((SYSTEMD / name).read_text())
    return cp


@pytest.fixture(autouse=True)
def _isolate_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(motor_lock, "LOCK_FILE", tmp_path / "motor.lock")
    monkeypatch.setattr(motor_lock, "HEARTBEAT_FILE", tmp_path / "heartbeat.json")
    monkeypatch.setattr(motor_lock, "REQUIRE_DAEMON_FREE", False)
    yield


def test_second_launch_mode_refused_by_shared_flock(monkeypatch):
    """A second launch mode is refused by the same exclusive file lock (L2)."""
    # Keep the daemon probe out of the way so the flock layer is what refuses.
    monkeypatch.setattr(
        motor_lock, "_check_daemon_free", lambda expected_app=None: (True, "test")
    )
    # Simulate the standalone guardian already holding the shared motor lock.
    with motor_lock._FileLock(motor_lock.LOCK_FILE):
        with pytest.raises(motor_lock.MotorLockHeld):
            with motor_lock.motor_lock(name="daemon-app", expected_app=APP):
                pass


@pytest.mark.parametrize(
    "state,holder,allowed",
    [
        ("local_app", APP, True),
        ("local_app", "other_app", False),
        ("remote_session", APP, False),
        ("free", None, False),
        ("local_app_and_remote", APP, False),
    ],
)
def test_daemon_slot_requires_its_own_exclusive_holder(
    monkeypatch, state, holder, allowed
):
    """The daemon slot only authorises this app when it is the sole local holder."""
    import urllib.request

    payload = json.dumps({"state": state, "holder_name": holder}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: BytesIO(payload))
    assert motor_lock._check_daemon_free(APP)[0] is allowed


def test_daemon_slot_fails_closed_when_status_unreachable(monkeypatch):
    """An unreachable daemon never authorises a managed start."""
    monkeypatch.setattr(motor_lock, "DAEMON_LOCK_URL", "http://localhost:1/no-such")
    assert motor_lock._check_daemon_free(APP)[0] is False


def test_systemd_units_keep_a_single_motor_owner():
    """Guardian and body conflict with each other; guardian never restarts on rc 3."""
    guardian = _unit("reachy-subconscious-guardian.service")
    body = _unit("reachy-subconscious-body.service")
    assert "reachy-subconscious-body.service" in guardian["Unit"]["Conflicts"]
    assert "reachy-subconscious-guardian.service" in body["Unit"]["Conflicts"]
    assert "3" in guardian["Service"]["RestartPreventExitStatus"].split()


def test_daemon_boot_unit_is_optional_not_standalone():
    """Only the optional oneshot POSTs start-app; standalone units never do."""
    for name in STANDALONE_UNITS:
        text = (SYSTEMD / name).read_text()
        assert "start-app" not in text, f"{name} must not trigger a daemon start"
    boot = _unit(BOOT_UNIT)
    assert boot["Service"]["Type"] == "oneshot"
    assert "start-app" in (SYSTEMD / BOOT_UNIT).read_text()


def test_app_entry_guards_precede_side_effects():
    """The motor lock is taken before the SDK/framework and refuses with rc 3."""
    main_src = (REPO / "reachy_subconscious_expression_app" / "main.py").read_text()
    assert "motor_lock(" in main_src
    assert main_src.index("motor_lock(") < main_src.index("super().wrapped_run(")
    assert "except MotorLockHeld" in main_src

    folded_src = (
        REPO / "reachy_subconscious_expression_app" / "folded_app.py"
    ).read_text()
    assert "def run(" in folded_src
    assert "def run_injected(" in folded_src
    assert "except MotorLockHeld" in folded_src
    assert folded_src.count("return 3") >= 2


def test_offline_inventory_register():
    """The offline inventory assets exist: entry points, units, runtime modules."""
    pyproject = (REPO / "pyproject.toml").read_text()
    assert "[project.entry-points.\"reachy_mini_apps\"]" in pyproject
    assert f"{APP} = \"{APP}.main:ReachySubconsciousExpressionApp\"" in pyproject
    assert "[project.scripts]" in pyproject
    for name in STANDALONE_UNITS + (BOOT_UNIT,):
        assert (SYSTEMD / name).is_file()
    pkg = REPO / "reachy_subconscious_expression_app"
    for rel in ("main.py", "folded_app.py", "core/motor_lock.py"):
        assert (pkg / rel).is_file()
"""IdleController — the idle-mode collaborator extracted from Guardian.

Exercised in isolation with fake actions, so no Guardian / motors / queue are
needed. The idle-mode config file is redirected to ``tmp_path`` so the timing
predicates use the documented defaults (enabled, 900s sleep, 45s animate).
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import idle_mode
from reachy_subconscious_expression_app.guardian.idle_controller import (
    IdleActions,
    IdleController,
)


@pytest.fixture(autouse=True)
def _isolate_idle_config(tmp_path, monkeypatch):
    monkeypatch.setattr(idle_mode, "IDLE_MODE_FILE", tmp_path / "idle-mode.json")


class _Recorder:
    """Captures which injected actions fired."""

    def __init__(self) -> None:
        self.slept: list[str] = []
        self.touched = 0
        self.armed = 0
        self.animated = 0

    def actions(self) -> IdleActions:
        return IdleActions(
            sleep=lambda reason: self.slept.append(reason),
            touch=lambda: setattr(self, "touched", self.touched + 1),
            arm_wake_word=lambda: setattr(self, "armed", self.armed + 1),
            animate=lambda: setattr(self, "animated", self.animated + 1),
        )


# ---- idle mode ON --------------------------------------------------------

def test_enter_records_state_and_arms_without_animating():
    c, rec = IdleController(), _Recorder()
    assert c.step(1000.0, rec.actions(), idle_enabled=True) == idle_mode.ACTION_ENTER
    assert c.since == 1000.0 and c.last_anim == 1000.0
    assert rec.armed == 1
    assert rec.animated == 0 and rec.slept == []


def test_animates_on_cadence(monkeypatch):
    # Defaults are long (animate_every=3600, sleep_after=900); pin short
    # cadence so the pure timing path is testable without reading live config.
    monkeypatch.setattr(idle_mode, "animate_every_s", lambda: 30.0)
    monkeypatch.setattr(idle_mode, "sleep_after_s", lambda: 900.0)
    c, rec = IdleController(), _Recorder()
    c.step(1000.0, rec.actions(), idle_enabled=True)          # ENTER
    assert c.step(1020.0, rec.actions(), idle_enabled=True) == idle_mode.ACTION_WAIT
    assert rec.animated == 0
    assert c.step(1050.0, rec.actions(), idle_enabled=True) == idle_mode.ACTION_ANIMATE
    assert rec.animated == 1 and c.last_anim == 1050.0


def test_escalates_to_sleep_after_window_and_clears_since():
    c, rec = IdleController(), _Recorder()
    c.step(0.0, rec.actions(), idle_enabled=True)             # ENTER
    assert c.step(901.0, rec.actions(), idle_enabled=True) == idle_mode.ACTION_SLEEP
    assert rec.slept == ["idle-mode"]
    assert c.since is None


# ---- idle mode OFF (fallback) --------------------------------------------

def test_fallback_autosleep_when_idle_off():
    c, rec = IdleController(), _Recorder()
    assert c.step(10.0, rec.actions(), idle_enabled=False,
                  autosleep_enabled=True) == "autosleep"
    assert rec.slept == ["inactivity-timer"]
    assert c.since is None


def test_fallback_stays_awake_when_idle_and_autosleep_off():
    c, rec = IdleController(), _Recorder()
    assert c.step(10.0, rec.actions(), idle_enabled=False,
                  autosleep_enabled=False) == "stay"
    assert rec.slept == [] and rec.touched == 1


# ---- reset ---------------------------------------------------------------

def test_reset_leaves_idle_mode():
    c = IdleController()
    c.since = 1234.0
    c.reset()
    assert c.since is None


def test_step_reads_live_toggles_when_not_overridden(monkeypatch):
    """With no explicit flags, step() consults the live idle_mode/autosleep
    toggles — idle OFF + autosleep OFF here means 'stay'."""
    from reachy_subconscious_expression_app.behaviours import autosleep
    monkeypatch.setattr(idle_mode, "enabled", lambda: False)
    monkeypatch.setattr(autosleep, "enabled", lambda: False)
    c, rec = IdleController(), _Recorder()
    assert c.step(10.0, rec.actions()) == "stay"

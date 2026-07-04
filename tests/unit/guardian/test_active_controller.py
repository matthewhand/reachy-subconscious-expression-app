"""ActiveModeController — noise-breach self-engage + camera-presence abort.

Driven with fake actions, an injected ``mode_enabled`` flag, and an isolated
active-mode config file, so no guardian / camera / motors are involved.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import active_mode
from reachy_subconscious_expression_app.guardian.active_controller import (
    ActiveModeActions,
    ActiveModeController,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(active_mode, "ACTIVE_MODE_FILE", tmp_path / "active-mode.json")


class _Rec:
    def __init__(self) -> None:
        self.chimed = self.started = self.det_on = self.det_off = self.term = 0

    def actions(self) -> ActiveModeActions:
        return ActiveModeActions(
            chime=lambda: setattr(self, "chimed", self.chimed + 1),
            start_conversation=lambda: setattr(self, "started", self.started + 1),
            start_detection=lambda: setattr(self, "det_on", self.det_on + 1),
            stop_detection=lambda: setattr(self, "det_off", self.det_off + 1),
            terminate_conversation=lambda: setattr(self, "term", self.term + 1),
            play_dance=lambda: None,
        )


def _ctrl_with_baseline(now=0.0):
    """A controller that has already seen one 'quiet' sample (baseline set)."""
    c, rec = ActiveModeController(), _Rec()
    c.on_noise_sample("quiet", now, idle=True, actions=rec.actions(), mode_enabled=True)
    return c, rec


# ---- noise-breach engage -------------------------------------------------

def test_engages_on_upward_breach_into_normal():
    c, rec = _ctrl_with_baseline()
    act = c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(),
                            mode_enabled=True)
    assert act == "engage"
    assert c.active is True
    assert (rec.chimed, rec.started, rec.det_on) == (1, 1, 1)


def test_no_engage_without_a_baseline_band():
    # First-ever sample can't be an edge (nothing to compare against).
    c, rec = ActiveModeController(), _Rec()
    assert c.on_noise_sample("normal", 0.0, idle=True, actions=rec.actions(),
                             mode_enabled=True) == "watch"
    assert c.active is False and rec.started == 0


def test_no_engage_when_disabled_or_not_idle():
    c, rec = _ctrl_with_baseline()
    assert c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(),
                             mode_enabled=False) == "watch"
    assert c.on_noise_sample("normal", 5.0, idle=False, actions=rec.actions(),
                             mode_enabled=True) == "watch"
    assert c.active is False


def test_sustained_high_level_does_not_re_engage():
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    c.reset()  # pretend that conversation ended
    # Level STAYS normal (no upward edge) -> must not re-fire.
    assert c.on_noise_sample("normal", 9.0, idle=True, actions=rec.actions(),
                             mode_enabled=True) == "watch"


# ---- camera-presence abort -----------------------------------------------

def test_presence_keeps_alive_and_rearms_window():
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    assert c.on_presence_tick(True, 500.0, actions=rec.actions()) == "present"
    assert c.last_person_seen_ts == 500.0
    # Far from the 900s window because someone was just seen.
    assert c.on_presence_tick(False, 600.0, actions=rec.actions()) == "waiting"
    assert rec.term == 0


def test_aborts_when_no_person_for_the_grace_window():
    active_mode.set_config(enabled=True, min_level="normal",
                           presence_grace_s=900, cooldown_s=30)
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    # No person ever seen; 901s later -> spurious, abort.
    assert c.on_presence_tick(False, 5.0 + 901, actions=rec.actions()) == "abort"
    assert c.active is False
    assert (rec.term, rec.det_off) == (1, 1)
    assert c.last_abort_ts == 5.0 + 901


def test_cooldown_blocks_immediate_re_engage_after_abort():
    active_mode.set_config(enabled=True, min_level="normal",
                           presence_grace_s=900, cooldown_s=30)
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    c.on_presence_tick(False, 5.0 + 901, actions=rec.actions())  # abort @ 906
    # A fresh breach 10s into the 30s cooldown is suppressed.
    c.on_noise_sample("quiet", 910.0, idle=True, actions=rec.actions(), mode_enabled=True)
    assert c.on_noise_sample("normal", 912.0, idle=True, actions=rec.actions(),
                             mode_enabled=True) == "cooldown"
    assert c.active is False


def test_presence_tick_is_noop_when_not_engaged():
    c, rec = ActiveModeController(), _Rec()
    assert c.on_presence_tick(False, 1000.0, actions=rec.actions()) == "idle"
    assert rec.term == 0

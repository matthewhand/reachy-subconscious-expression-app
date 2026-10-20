"""Issue #82 — subconscious loop ticks slower while motors rest."""

from __future__ import annotations

from unittest.mock import MagicMock

from reachy_subconscious_expression_app.subconscious.service import SubconsciousService
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


def _svc(**kw):
    return SubconsciousService(
        queue=MagicMock(drain=MagicMock(return_value=[]),
                        depth=MagicMock(return_value=0)),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=MagicMock(),
        **kw,
    )


def test_tick_interval_is_0_5_to_1s_while_motors_rest():
    svc = _svc()
    svc.motors_resting = True
    interval = svc._tick_interval()
    assert 0.5 <= interval <= 1.0


def test_tick_interval_is_0_1s_when_motors_are_live():
    svc = _svc()
    svc.motors_resting = False
    assert svc._tick_interval() == SubconsciousService.POLL_INTERVAL_S
    assert svc._tick_interval() == 0.1

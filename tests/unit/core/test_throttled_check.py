"""Per-frame gates must not hit the filesystem on every 20 ms frame.

Under GIL contention every stat/open on the conversation loop costs a
GIL hand-back (~5 ms on the robot), which starved the WebRTC loop.
"""
from reachy_subconscious_expression_app.core.throttled_check import ThrottledCheck


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def test_check_runs_at_most_once_per_interval_and_then_refreshes():
    clock, calls, answer = _Clock(), [], [True]

    def probe() -> bool:
        calls.append(clock.t)
        return answer[0]

    gate = ThrottledCheck(probe, interval_s=0.25, clock=clock)
    assert gate() is True
    for _ in range(15):  # 0.30 s of 20 ms frames
        clock.t += 0.02
        assert gate() is True
    assert len(calls) == 2  # first call + one refresh after 0.25 s
    answer[0] = False
    clock.t += 0.3
    assert gate() is False
    assert len(calls) == 3


def test_reset_forces_a_fresh_check():
    clock, calls = _Clock(), []
    gate = ThrottledCheck(lambda: calls.append(1) or True, interval_s=10.0, clock=clock)
    gate()
    gate.reset()
    gate()
    assert len(calls) == 2


def test_a_raising_probe_is_not_cached():
    clock, calls = _Clock(), []

    def probe() -> bool:
        calls.append(1)
        raise OSError("disk")

    gate = ThrottledCheck(probe, interval_s=10.0, clock=clock)
    for _ in range(2):
        try:
            gate()
        except OSError:
            pass
    assert len(calls) == 2


def test_epoch_change_invalidates_at_once():
    clock, calls, ep = _Clock(), [], [0]
    gate = ThrottledCheck(lambda: calls.append(1) or True, interval_s=10.0,
                          clock=clock, epoch=lambda: ep[0])
    gate()
    gate()
    ep[0] += 1
    gate()
    assert len(calls) == 2


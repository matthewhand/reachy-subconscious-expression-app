"""Issue #56 (C2): the guardian control-verb queue.

* Writers and the consumer share an flock, so a verb written while the
  guardian drains is neither lost nor run twice.
* ``kill_motors`` jumps the queue.
* A stale queue left by a dead guardian is discarded at startup.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc


@pytest.fixture
def qfile(tmp_path):
    return tmp_path / "reachy-guardian-request.txt"


def test_drain_returns_fifo_and_empties(qfile):
    assert lc.write_guardian_request(lc.VERB_EXIT_GUARD, path=qfile)
    assert lc.write_guardian_request(lc.VERB_WAKE, arg="statue", path=qfile)
    assert lc.write_guardian_request(lc.VERB_TERMINATE_CONV, path=qfile)
    got = lc.drain_guardian_requests(qfile)
    assert got == [("exit_guard", None), ("wake", "statue"),
                   ("terminate_conv", None)]
    assert not qfile.exists()
    assert lc.drain_guardian_requests(qfile) == []


def test_legacy_two_line_payload_still_parses(qfile):
    qfile.write_text("sleep\nrequest\n")
    assert lc.drain_guardian_requests(qfile) == [("sleep", None)]


def test_embedded_newline_cannot_smuggle_a_second_verb(qfile):
    lc.write_guardian_request(lc.VERB_LOOK_AT, arg="cat\nkill_motors", path=qfile)
    got = lc.drain_guardian_requests(qfile)
    assert len(got) == 1 and got[0][0] == "look_at"


def test_kill_motors_jumps_the_queue_stably():
    q = [("wake", None), ("look_at", "dog"), ("kill_motors", None),
         ("sleep", None), ("kill_motors", "x")]
    assert lc.prioritise_requests(q) == [
        ("kill_motors", None), ("kill_motors", "x"),
        ("wake", None), ("look_at", "dog"), ("sleep", None)]


def test_concurrent_writers_and_drainer_lose_and_duplicate_nothing(qfile):
    """Hammer the queue from 4 writer threads while a drainer loops; every
    token must come out exactly once. Without the flock the drainer's
    read → unlink window drops appends (and the RMW writers clobber each
    other)."""
    n_writers, per = 4, 60
    out: list[str] = []
    done = threading.Event()

    def writer(w):
        for i in range(per):
            assert lc.write_guardian_request("look_at", arg=f"{w}-{i}", path=qfile)

    def drainer():
        while not done.is_set():
            out.extend(a for _v, a in lc.drain_guardian_requests(qfile))
            time.sleep(0.0005)
        out.extend(a for _v, a in lc.drain_guardian_requests(qfile))

    d = threading.Thread(target=drainer)
    d.start()
    ws = [threading.Thread(target=writer, args=(w,)) for w in range(n_writers)]
    for t in ws:
        t.start()
    for t in ws:
        t.join()
    done.set()
    d.join()
    expected = {f"{w}-{i}" for w in range(n_writers) for i in range(per)}
    assert len(out) == len(expected), (len(out), len(expected))
    assert set(out) == expected


def test_consume_full_is_locked_and_fifo(qfile):
    lc.write_guardian_request("sleep", path=qfile)
    lc.write_guardian_request("wake", arg="no_conv", path=qfile)
    assert lc.consume_guardian_request_full(qfile) == ("sleep", None)
    assert lc.consume_guardian_request_full(qfile) == ("wake", "no_conv")
    assert lc.consume_guardian_request_full(qfile) == (None, None)


def test_stale_queue_discarded_fresh_kept(qfile):
    lc.write_guardian_request("wake", path=qfile)
    old = time.time() - 120
    os.utime(qfile, (old, old))
    assert lc.discard_stale_guardian_requests(10.0, path=qfile) == ["wake"]
    assert not qfile.exists()
    lc.write_guardian_request("kill_motors", path=qfile)
    assert lc.discard_stale_guardian_requests(10.0, path=qfile) == []
    assert lc.drain_guardian_requests(qfile) == [("kill_motors", None)]


class _PollHarness:
    """Run one real ``_request_poll_loop`` iteration against stubs."""

    def __init__(self, orch, order):
        self._stop = threading.Event()
        self.order = order
        self.REQUEST_POLL_FAST_S = 0.01
        for name in ("_enforce_conversation_active_only", "_reconcile_statue",
                     "_reconcile_wake_word_sleep_only",
                     "_reconcile_camera_stream", "_reconcile_urgent_notify_wake"):
            setattr(self, name, (lambda n=name: order.append(n)))

    def _drop_reenable_after_kill(self, verbs, **_kw):  # issue #54 batch filter
        return verbs

    def _handle_request_verb(self, action, reason, arg=None):
        self.order.append(action)
        if len([o for o in self.order if not o.startswith("_")]) >= 3:
            self._stop.set()


def test_poll_loop_runs_kill_motors_before_reconcile_and_queue(qfile, monkeypatch):
    from reachy_subconscious_expression_app.guardian import orchestrator as orch
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(qfile))
    assert lc.guardian_request_file() == qfile
    lc.write_guardian_request("wake", path=qfile)
    lc.write_guardian_request("look_at", arg="cat", path=qfile)
    lc.write_guardian_request("kill_motors", path=qfile)
    order: list[str] = []
    h = _PollHarness(orch, order)
    t = threading.Thread(target=orch.Guardian._request_poll_loop, args=(h,))
    t.start()
    t.join(5)
    assert not t.is_alive()
    assert order[0] == "kill_motors", order
    assert order.index("_reconcile_statue") < order.index("wake") < order.index("look_at")


def test_retain_priority_drops_wake_keeps_kill(qfile):
    """Sleep-locked boot: a leftover wake must not survive alongside kill.

    Deploy appends kill_motors onto an old wake file (mtime refresh); without
    this filter the wake would clear the sleep lock on the first poll tick.
    """
    assert lc.write_guardian_request(lc.VERB_WAKE, path=qfile)
    assert lc.write_guardian_request(lc.VERB_ENABLE_MOTORS, path=qfile)
    assert lc.write_guardian_request(lc.VERB_KILL_MOTORS, path=qfile)
    dropped = lc.retain_priority_guardian_requests(path=qfile)
    assert set(dropped) == {"wake", "enable_motors"}
    assert lc.drain_guardian_requests(qfile) == [("kill_motors", None)]


def test_retain_priority_empties_when_no_kill(qfile):
    assert lc.write_guardian_request(lc.VERB_WAKE, arg="statue", path=qfile)
    assert lc.write_guardian_request(lc.VERB_SLEEP, path=qfile)
    dropped = lc.retain_priority_guardian_requests(path=qfile)
    assert set(dropped) == {"wake:statue", "sleep"}
    assert not qfile.exists()


def test_retain_priority_noop_when_only_kill(qfile):
    assert lc.write_guardian_request(lc.VERB_KILL_MOTORS, path=qfile)
    assert lc.retain_priority_guardian_requests(path=qfile) == []
    assert lc.drain_guardian_requests(qfile) == [("kill_motors", None)]

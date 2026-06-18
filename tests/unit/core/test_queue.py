"""Tests for the cross-process desires queue (M72 race-condition fix).

The queue file is written by many independent OS processes and drained by
one. M72 added an ``fcntl.flock`` sidecar lock so enqueue / drain / clear are
mutually exclusive across processes. These tests prove:

  - basic API (enqueue / drain / depth / clear / tail) still behaves;
  - a high-concurrency hammer of enqueue-vs-drain loses NO writes and
    creates NO duplicates (the core race fix);
  - a pre-existing torn/garbage line is skipped while valid lines survive;
  - a multiprocessing hammer (separate OS processes, the real-world case)
    also loses nothing.
"""

from __future__ import annotations

import multiprocessing as mp
import threading
import time
from pathlib import Path
from uuid import UUID

import pytest

from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire


@pytest.fixture
def queue_path(tmp_path: Path) -> Path:
    return tmp_path / "desires.jsonl"


def _desire(tag: str) -> MotionDesire:
    """A valid desire carrying an identifying note so we can track it."""
    return MotionDesire(
        source="tool_call",
        intent="greet",
        context={"last_user_utterance": tag},
    )


# ---- basic API still works ----------------------------------------------

def test_enqueue_then_drain_roundtrip(queue_path):
    q = DesiresQueue(path=queue_path)
    d = MotionDesire(source="tool_call", intent="amused")
    ack = q.enqueue(d)
    assert ack["queued"] is True
    assert ack["desire_id"] == str(d.id)
    assert ack["queue_depth"] == 1

    drained = q.drain()
    assert [x.id for x in drained] == [d.id]
    # drained = truncated
    assert q.drain() == []
    assert q.depth() == 0


def test_depth_and_clear(queue_path):
    q = DesiresQueue(path=queue_path)
    for _ in range(3):
        q.enqueue(MotionDesire(source="ambient", intent="calm"))
    assert q.depth() == 3
    q.clear()
    assert q.depth() == 0
    assert q.drain() == []


def test_tail_is_readonly_and_recent(queue_path):
    q = DesiresQueue(path=queue_path)
    ids = []
    for i in range(5):
        d = MotionDesire(source="tool_call", intent="greet")
        ids.append(d.id)
        q.enqueue(d)
    tailed = q.tail(2)
    assert [x.id for x in tailed] == ids[-2:]
    # tail must NOT consume the queue
    assert q.depth() == 5


def test_drain_empty_and_missing_file(queue_path):
    q = DesiresQueue(path=queue_path)
    assert q.drain() == []  # file never created
    q.clear()  # creates empty file
    assert q.drain() == []


# ---- torn / garbage line resilience -------------------------------------

def test_drain_skips_garbage_keeps_valid(queue_path):
    q = DesiresQueue(path=queue_path)
    good = MotionDesire(source="tool_call", intent="greet")
    # A pre-existing malformed line (e.g. a torn write from a crash before
    # the lock existed) plus a half-line, surrounding a valid one.
    queue_path.write_text(
        "not-json\n"
        + '{"source": "tool_call", "intent":\n'  # torn json
        + good.model_dump_json() + "\n"
    )
    out = q.drain()
    assert [x.id for x in out] == [good.id]
    # everything consumed, including the garbage
    assert q.depth() == 0


# ---- the core race: threads hammering enqueue vs drain -------------------

def test_concurrent_enqueue_and_drain_loses_nothing(queue_path):
    """N writer threads append while a drainer thread repeatedly drains.

    The UNION of everything ever drained (plus whatever is left in the file
    at the end) must EXACTLY equal the set enqueued: no lost writes, no
    duplicates. Without the flock this fails because an append can land
    between the drainer's readlines() and its truncate.
    """
    q = DesiresQueue(path=queue_path)

    n_writers = 8
    per_writer = 60
    total = n_writers * per_writer

    expected_tags = {f"w{w}-{i}" for w in range(n_writers) for i in range(per_writer)}

    start = threading.Barrier(n_writers + 1)
    stop = threading.Event()
    drained_tags: list[str] = []
    drain_errors: list[Exception] = []

    def writer(w: int) -> None:
        start.wait()
        for i in range(per_writer):
            q.enqueue(_desire(f"w{w}-{i}"))

    def drainer() -> None:
        start.wait()
        try:
            # Keep draining until writers are done AND the file is empty.
            while not stop.is_set() or q.depth() > 0:
                for d in q.drain():
                    drained_tags.append(d.context.last_user_utterance)
                time.sleep(0.001)
            # final sweep
            for d in q.drain():
                drained_tags.append(d.context.last_user_utterance)
        except Exception as e:  # pragma: no cover - surfaced via assert below
            drain_errors.append(e)

    writers = [threading.Thread(target=writer, args=(w,)) for w in range(n_writers)]
    dthread = threading.Thread(target=drainer)
    dthread.start()
    for t in writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    dthread.join(timeout=10)

    assert not drain_errors, f"drainer raised: {drain_errors}"
    assert not dthread.is_alive(), "drainer did not finish"

    # Anything still sitting in the file counts too (drainer may have stopped
    # the instant before a last append landed).
    for d in q.drain():
        drained_tags.append(d.context.last_user_utterance)

    assert len(drained_tags) == total, (
        f"expected {total} items, got {len(drained_tags)} "
        f"(lost={total - len(set(drained_tags) & expected_tags)})"
    )
    # No duplicates.
    assert len(drained_tags) == len(set(drained_tags)), "duplicate desires drained"
    # Exact set match: nothing lost, nothing invented.
    assert set(drained_tags) == expected_tags


# ---- multiprocessing hammer: the real cross-process case -----------------

def _mp_writer(path_str: str, w: int, per_writer: int) -> None:
    q = DesiresQueue(path=Path(path_str))
    for i in range(per_writer):
        q.enqueue(_desire(f"p{w}-{i}"))


def _mp_drainer(path_str: str, stop_path_str: str, out_q: "mp.Queue") -> None:
    q = DesiresQueue(path=Path(path_str))
    stop_flag = Path(stop_path_str)
    while not stop_flag.exists() or q.depth() > 0:
        for d in q.drain():
            out_q.put(d.context.last_user_utterance)
        time.sleep(0.001)
    for d in q.drain():
        out_q.put(d.context.last_user_utterance)


def test_concurrent_multiprocess_loses_nothing(queue_path, tmp_path):
    """Same invariant but across real OS processes (the production case)."""
    ctx = mp.get_context("spawn")
    n_writers = 4
    per_writer = 40
    total = n_writers * per_writer
    expected = {f"p{w}-{i}" for w in range(n_writers) for i in range(per_writer)}

    stop_flag = tmp_path / "stop.flag"
    out_q: "mp.Queue" = ctx.Queue()

    drainer = ctx.Process(
        target=_mp_drainer, args=(str(queue_path), str(stop_flag), out_q)
    )
    drainer.start()

    writers = [
        ctx.Process(target=_mp_writer, args=(str(queue_path), w, per_writer))
        for w in range(n_writers)
    ]
    for p in writers:
        p.start()
    for p in writers:
        p.join(timeout=30)
        assert p.exitcode == 0, f"writer exited with {p.exitcode}"

    stop_flag.write_text("")

    drained: list[str] = []
    # Collect until the drainer has finished and the queue is empty.
    drainer.join(timeout=30)
    assert drainer.exitcode == 0, f"drainer exited with {drainer.exitcode}"
    while not out_q.empty():
        drained.append(out_q.get())

    assert len(drained) == total, f"expected {total}, got {len(drained)}"
    assert len(drained) == len(set(drained)), "duplicate desires across processes"
    assert set(drained) == expected

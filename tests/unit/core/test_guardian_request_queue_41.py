"""Issue #41: guardian verb queue cap + concurrent append.

Issue #56 already flocks the read-append-write. This file covers the
remaining #41 hole: the queue is unbounded while every other append-only
structure in ``live_contracts`` is capped at 500.
"""

from __future__ import annotations

import threading

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc


@pytest.fixture
def qfile(tmp_path):
    return tmp_path / "reachy-guardian-request.txt"


def test_max_queued_verbs_mirrors_other_bounds():
    assert lc.MAX_QUEUED_VERBS == 500
    assert lc.MAX_QUEUED_VERBS == lc.MAX_TRANSCRIPT_LINES
    assert lc.MAX_QUEUED_VERBS == lc.MAX_GUARDIAN_STATE_HISTORY_LINES
    assert lc.MAX_QUEUED_VERBS == lc.MAX_WAKE_EVENT_HISTORY_LINES


def test_queue_is_capped_keeps_newest(qfile, monkeypatch):
    """A wedged poll loop must not grow the tmpfs queue without a ceiling.

    Newest verbs stay (same rule as the transcript / history rings) so an
    e-stop clicked after a flood of look_ats is not the line that drops.
    """
    monkeypatch.setattr(lc, "MAX_QUEUED_VERBS", 8)
    for i in range(12):
        assert lc.write_guardian_request("look_at", arg=str(i), path=qfile)
    got = lc.drain_guardian_requests(qfile)
    assert len(got) == 8
    assert [a for _v, a in got] == [str(i) for i in range(4, 12)]


def test_n_concurrent_writes_all_present_after_consume(qfile):
    """DoD: N concurrent write_guardian_request calls, all N after consume."""
    n = 24
    errors: list[BaseException] = []

    def writer(i: int) -> None:
        try:
            assert lc.write_guardian_request("look_at", arg=f"v{i}", path=qfile)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    got = lc.drain_guardian_requests(qfile)
    assert {a for _v, a in got} == {f"v{i}" for i in range(n)}
    assert len(got) == n

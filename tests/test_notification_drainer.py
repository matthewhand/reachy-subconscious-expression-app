"""M20.6 — last-mile drainer: NotificationQueue → DesiresQueue.

Contract tests for `drain_notifications_to_desires`. The drainer is the
bridge that turns a POST /notify into actual motor motion. These tests
pin the four safety constraints:

  1. Singleton enforcement is delegated to M1.7 motor_lock. We don't
     verify the lock here; instead `test_drainer_is_a_plain_function_no_threads`
     asserts the public API is a synchronous function with no thread/process
     creation — there is exactly one drainer per subconscious process.
  2. Rate cap: at most `max_per_tick` desires per call.
  3. Coalesce window: identical (source, message) inside the window is
     dropped + mark_delivered'd.
  4. Backpressure: when desires depth >= threshold, the tick is skipped.

Also covered: LLM-failure fallback, schema validity of the produced
desire, the service-tick try/except wrapper, and the pre-prompt write
on the silent path.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from reachy_subconscious_expression_app import notifications as notif_mod
from reachy_subconscious_expression_app.notifications import (
    NotificationClassification,
    NotificationQueue,
    NotificationRequest,
    drain_notifications_to_desires,
)
from reachy_subconscious_expression_app.queue import DesiresQueue
from reachy_subconscious_expression_app.schema import MotionDesire


@pytest.fixture
def notif_q(tmp_path):
    return NotificationQueue(path=tmp_path / "notifications.jsonl")


@pytest.fixture
def desires_q(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


@pytest.fixture
def coalesce():
    """Fresh coalesce dict per test — isolation from the module-level
    singleton so tests don't smear into each other."""
    return {}


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """Default: classify_notification returns None → fallback is used.

    Individual tests that want a specific classification override this.
    """
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: None)


@pytest.fixture
def pre_prompt_redirect(tmp_path, monkeypatch):
    """Redirect the pre-prompt file to a tmp path; return the path."""
    p = tmp_path / "pending-notifs.jsonl"
    monkeypatch.setattr(notif_mod, "PRE_PROMPT_FILE", p)
    return p


# ---- Test 1 — empty queue: no-op --------------------------------------------


def test_empty_notification_queue_is_noop(notif_q, desires_q, coalesce):
    """Drainer over an empty queue returns all zeros and writes nothing."""
    out = drain_notifications_to_desires(
        notif_queue=notif_q,
        desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out == {
        "drained": 0,
        "skipped_coalesced": 0,
        "skipped_backpressure": 0,
        "errors": 0,
    }
    assert desires_q.depth() == 0


# ---- Test 2 — low-urgency silent path --------------------------------------


def test_low_urgency_produces_silent_desire_and_pre_prompt(
    notif_q, desires_q, coalesce, pre_prompt_redirect, monkeypatch,
):
    """Low urgency: silent desire (no announce_text) + pre-prompt entry +
    mark_delivered called (which auto-ACKs)."""
    # Force a classification we control.
    classified = NotificationClassification(
        urgency="low", intent="reminder",
        spoken_announcement="Pick up milk on the way home.",
        prosody="calm",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)

    notif_q.enqueue(NotificationRequest(
        message="Pick up milk", source="ha.shopping"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )

    assert out["drained"] == 1
    assert out["errors"] == 0
    # Exactly one desire enqueued
    assert desires_q.depth() == 1
    # Schema-valid, no announce_text (silent path), source=reaction
    desires = desires_q.drain()
    assert len(desires) == 1
    d = desires[0]
    assert d.source == "reaction"
    assert d.announce_text is None
    # Pre-prompt entry written
    assert pre_prompt_redirect.exists()
    rows = [json.loads(l) for l in pre_prompt_redirect.read_text().splitlines() if l.strip()]
    assert len(rows) == 1
    assert rows[0]["message"] == "Pick up milk"
    assert rows[0]["urgency"] == "low"
    # Auto-ACK: low urgency mark_delivered should remove from peek_due_for_announce
    assert notif_q.peek_due_for_announce() == []


# ---- Test 3 — critical urgency: loud path ----------------------------------


def test_critical_urgency_produces_loud_desire_with_announce_text(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """High/critical: announce_text is set; mark_delivered leaves it
    unacked (peek_due_for_announce still returns it)."""
    classified = NotificationClassification(
        urgency="critical", intent="alert",
        spoken_announcement="Water leak detected in the basement!",
        prosody="serious",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)

    notif_q.enqueue(NotificationRequest(
        message="Leak!", urgency="critical", source="ha.sensor"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )

    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 1
    d = desires[0]
    assert d.announce_text == "Water leak detected in the basement!"
    # Critical → not interruptible
    assert d.interruptible is False
    # NOT auto-ACK'd: still due for announce
    still_due = notif_q.peek_due_for_announce()
    assert len(still_due) == 1


# ---- Test 4 — coalesce within window ---------------------------------------


def test_coalesce_drops_duplicate_within_60s(notif_q, desires_q, coalesce):
    """Same (source, message) fired twice inside the window → second is
    skipped + mark_delivered."""
    req_kw = {"message": "Doorbell", "source": "ha.doorbell"}
    notif_q.enqueue(NotificationRequest(**req_kw))
    out1 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out1["drained"] == 1
    assert desires_q.depth() == 1

    # Fire the same notification again
    notif_q.enqueue(NotificationRequest(**req_kw))
    out2 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out2["drained"] == 0
    assert out2["skipped_coalesced"] == 1
    # Desires depth unchanged: no new motor work was enqueued
    assert desires_q.depth() == 1
    # The duplicate was mark_delivered'd → not still pending
    assert notif_q.peek_due_for_announce() == []


# ---- Test 5 — coalesce expires after window --------------------------------


def test_coalesce_releases_after_window(notif_q, desires_q, coalesce):
    """Same (source, message) AFTER the coalesce window → both fire."""
    req = NotificationRequest(message="Doorbell", source="ha.doorbell")
    notif_q.enqueue(req)
    out1 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce, coalesce_window_s=60.0,
    )
    assert out1["drained"] == 1

    # Backdate the coalesce entry so the second call falls outside the window
    key = (req.source or "", req.message)
    assert key in coalesce
    coalesce[key] = time.time() - 120.0

    notif_q.enqueue(NotificationRequest(message="Doorbell", source="ha.doorbell"))
    out2 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce, coalesce_window_s=60.0,
    )
    assert out2["drained"] == 1
    assert out2["skipped_coalesced"] == 0
    # Two distinct desires now in the queue (one drained earlier, one now;
    # depth is cumulative since drain was never called between)
    assert desires_q.depth() == 2


# ---- Test 6 — backpressure --------------------------------------------------


def test_backpressure_skips_tick_when_desires_deep(
    notif_q, desires_q, coalesce, tmp_path,
):
    """Pre-fill the desires queue past the threshold; drainer skips."""
    # Inject 5 lines directly so we don't need real MotionDesires
    desires_q.path.write_text("\n".join(["{}"] * 5) + "\n")
    assert desires_q.depth() == 5

    notif_q.enqueue(NotificationRequest(message="Should not fire"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce, backpressure_threshold=5,
    )
    assert out["skipped_backpressure"] == 1
    assert out["drained"] == 0
    # Notification still pending — drainer did NOT mark_delivered it
    assert len(notif_q.peek_due_for_announce()) == 1


# ---- Test 7 — rate cap (max_per_tick) --------------------------------------


def test_max_per_tick_caps_drains(notif_q, desires_q, coalesce):
    """With 3 pending notifications, max_per_tick=1 → only 1 drained."""
    notif_q.enqueue(NotificationRequest(message="One", source="a"))
    notif_q.enqueue(NotificationRequest(message="Two", source="b"))
    notif_q.enqueue(NotificationRequest(message="Three", source="c"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce, max_per_tick=1,
    )
    assert out["drained"] == 1
    assert desires_q.depth() == 1
    # 2 notifications still pending
    assert len(notif_q.peek_due_for_announce()) == 2


# ---- Test 8 — LLM failure → fallback used ----------------------------------


def test_llm_failure_uses_fallback_and_still_produces_desire(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """classify_notification returns None → fallback_classification runs +
    a valid desire is still enqueued."""
    # autouse fixture already stubs classify_notification → None, but
    # let's be explicit + ensure no exception either.
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: None)
    notif_q.enqueue(NotificationRequest(
        message="Stove left on", urgency="high", source="ha.kitchen"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    assert out["errors"] == 0
    desires = desires_q.drain()
    assert len(desires) == 1
    # Fallback emits a high/critical → alert intent + announce_text
    assert desires[0].announce_text is not None
    assert "Stove left on" in desires[0].announce_text


# ---- Test 9 — service-tick swallows drainer exceptions ---------------------


def test_service_main_loop_swallows_drainer_exception(monkeypatch, tmp_path):
    """If `drain_notifications_to_desires` raises, the subconscious main
    loop must NOT crash. We verify by patching the symbol used inside the
    service module + driving one tick through a minimal SubconsciousService
    stand-in that mirrors the try/except wrapper."""
    # Import the module so we can patch its bound name.
    from reachy_subconscious_expression_app.subconscious import service as svc_mod

    boom_called = {"n": 0}

    def boom(*a, **kw):
        boom_called["n"] += 1
        raise RuntimeError("drainer exploded")

    monkeypatch.setattr(svc_mod, "drain_notifications_to_desires", boom)

    # Re-implement just the inner try/except wrapper from the run() loop
    # so we don't need a real ReachyMini / motor_lock.
    log_called = {"n": 0}

    def fake_log_exception(*a, **kw):
        log_called["n"] += 1

    monkeypatch.setattr(svc_mod.log, "exception", fake_log_exception)

    # Drive the same code path the loop uses.
    desires_q = DesiresQueue(path=tmp_path / "desires.jsonl")
    try:
        svc_mod.drain_notifications_to_desires(desires_queue=desires_q)
    except Exception:
        # The actual loop wraps this in try/except. We want to assert the
        # *symbol the loop calls* is the one we just stubbed, and that
        # the exception is the kind the loop logs + swallows.
        pass

    assert boom_called["n"] == 1

    # And now assert the loop body itself contains the swallowing wrapper
    # — read the source file and confirm the call is wrapped in try/except
    # at run() level. (Defense-in-depth: catches accidental removal of the
    # wrapper in a future refactor.)
    src = Path(svc_mod.__file__).read_text()
    # Find the drain call site and confirm it sits inside a `try:` block
    assert "drain_notifications_to_desires(" in src
    # crude but effective: the try/except wrapping must appear before the
    # call in source order
    idx_try = src.find("try:\n                            drain_notifications_to_desires")
    assert idx_try >= 0, (
        "drain_notifications_to_desires call must be wrapped in try/except "
        "inside the subconscious main loop"
    )


# ---- Test 10 — desire is schema-valid + uses Source=reaction ---------------


def test_drained_desire_is_schema_valid_motiondesire(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """The desire actually written to the queue must round-trip through
    `MotionDesire.model_validate_json` cleanly + carry Source=reaction."""
    classified = NotificationClassification(
        urgency="medium", intent="inform",
        spoken_announcement="Package delivered.",
        prosody="calm",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)

    notif_q.enqueue(NotificationRequest(
        message="Package delivered", source="ha.delivery"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1

    # Re-parse the raw queue file to assert schema-validity from the wire.
    raw_lines = [l for l in desires_q.path.read_text().splitlines() if l.strip()]
    assert len(raw_lines) == 1
    d = MotionDesire.model_validate_json(raw_lines[0])
    assert d.source == "reaction"
    # Medium urgency → silent path; no announce_text
    assert d.announce_text is None
    # Prosody passed through
    assert d.prosody == "calm"
    # Context carries the source tag for debugging
    assert d.context is not None
    assert d.context.tool_call_id == "notify:ha.delivery"


# ---- Test 11 — singleton: function is synchronous, no thread spawned -------


def test_drainer_is_a_plain_function_no_threads(notif_q, desires_q, coalesce):
    """Safety constraint #1: the drainer must not spawn threads or processes.

    We snapshot the thread count, call the drainer, snapshot again. The
    motor_lock (M1.7) guarantees one subconscious process; the drainer
    riding inside that process must add zero concurrency primitives.
    """
    notif_q.enqueue(NotificationRequest(message="Hello", source="x"))
    before = threading.active_count()
    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    after = threading.active_count()
    # Allow some small jitter from logging handlers etc., but no NEW threads
    assert after <= before


# ---- Test 12 — pre-classified payload bypasses the LLM ---------------------


def test_pre_classified_payload_bypasses_llm(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """If `data.classified` is present on the request, we honor it and
    never call classify_notification. Saves a round-trip + lets HA
    automations pre-tag notifications they classified themselves."""
    sentinel = {"called": 0}

    def must_not_call(*a, **kw):
        sentinel["called"] += 1
        return None

    monkeypatch.setattr(notif_mod, "classify_notification", must_not_call)

    notif_q.enqueue(NotificationRequest(
        message="Pre-tagged",
        source="ha.auto",
        data={"classified": {
            "urgency": "high", "intent": "alert",
            "spoken_announcement": "Pre-tagged alert text.",
            "prosody": "serious",
        }},
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    assert sentinel["called"] == 0
    desires = desires_q.drain()
    assert desires[0].announce_text == "Pre-tagged alert text."

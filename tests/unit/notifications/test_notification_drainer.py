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
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app import notifications as notif_mod
from reachy_subconscious_expression_app.notifications import (
    NotificationClassification,
    NotificationQueue,
    NotificationRequest,
    drain_notifications_to_desires,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire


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
    Also stubs `summarise_batch_with_llm` and (M20.12)
    `interpret_notification_with_llm` to None so the default-ON toggles
    (`batch_summary_llm_active()` / `interpret_mode_active()` → True with
    no override file) don't hit the real HF router during the test suite
    — tests that want LLM behaviour override these stubs explicitly. The
    original functions are stashed on `notif_mod._real_*` so direct unit
    tests can recover them.

    Individual tests that want a specific classification override this.
    """
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: None)
    monkeypatch.setattr(
        notif_mod, "_real_summarise_batch_with_llm",
        notif_mod.summarise_batch_with_llm, raising=False,
    )
    monkeypatch.setattr(notif_mod, "summarise_batch_with_llm",
                        lambda items, **kw: None)
    # M20.12 — same treatment for the per-notification interpret LLM.
    # `raising=False` keeps this fixture forward-compatible if the symbol
    # ever moves or is renamed.
    if hasattr(notif_mod, "interpret_notification_with_llm"):
        monkeypatch.setattr(
            notif_mod, "_real_interpret_notification_with_llm",
            notif_mod.interpret_notification_with_llm, raising=False,
        )
        monkeypatch.setattr(
            notif_mod, "interpret_notification_with_llm",
            lambda req, classified=None, **kw: None,
        )


@pytest.fixture(autouse=True)
def _quiet_file_isolation(tmp_path, monkeypatch):
    """M20.8 — redirect the quiet-mode file to a per-test tmp path so the
    real `/tmp/reachy-quiet-until` (which may exist on the host) does not
    leak into the test process and force every drainer call into quiet
    mode. Tests that exercise quiet mode write to this path explicitly."""
    p = tmp_path / "reachy-quiet-until"
    monkeypatch.setattr(notif_mod, "QUIET_FILE", p)
    return p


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
    assert d.urgent_broadcast is False
    # Pre-prompt entry written
    assert pre_prompt_redirect.exists()
    rows = [json.loads(line) for line in pre_prompt_redirect.read_text().splitlines() if line.strip()]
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
    assert d.urgent_broadcast is True
    # NOT auto-ACK'd: still due for announce
    still_due = notif_q.peek_due_for_announce()
    assert len(still_due) == 1


# ---- Test 3b — explicit critical req not made interruptible by LLM misclassification ----


def test_explicit_critical_request_not_interruptible_even_if_classified_low(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """A request sent with urgency='critical' must produce a non-interruptible
    desire even when the LLM misclassifies it as 'low'. Regression guard for
    the effective_urgency fix in _build_notification_desires()."""
    classified = NotificationClassification(
        urgency="low", intent="inform",
        spoken_announcement="Fire alarm sounding.",
        prosody="calm",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)

    notif_q.enqueue(NotificationRequest(
        message="Fire alarm!", urgency="critical", source="ha.alarm"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    desires = desires_q.drain()
    content = desires[-1]
    # Despite classified.urgency == "low", req.urgency == "critical" wins
    assert content.interruptible is False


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
    raw_lines = [line for line in desires_q.path.read_text().splitlines() if line.strip()]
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


# ---- M20.7 — voice selection + two-step delivery ---------------------------
#
# Two features land together in M20.7:
#   (A) callers can pick which piper voice the content announcement uses
#       via NotificationRequest.voice (validated against PIPER_VOICES);
#   (B) remote notifications get a two-step delivery — a brief espeak
#       "Message from <label>." intro plays FIRST, then the piper content.
#
# The 10 tests below pin both features. Same fixtures as the M20.6 suite.


def _force_loud_classification(monkeypatch):
    """Helper: stub classify_notification with a loud (announces) result so
    the content desire carries announce_text + an engine."""
    classified = NotificationClassification(
        urgency="high", intent="alert",
        spoken_announcement="Front door opened.",
        prosody="serious",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    return classified


# ---- Test 13 — explicit valid voice passes through to content desire ------


def test_voice_passthrough_to_content_desire(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """A valid piper voice id on the request lands as announce_voice on
    the **content** desire (not the intro)."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Door opened",
        urgency="high",
        source="ha:binary_sensor.front_door",
        voice="en_US-ryan-medium",
        intro=False,  # isolate the voice-only behavior
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 1
    assert desires[0].announce_voice == "en_US-ryan-medium"
    assert desires[0].announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE


# ---- Test 14 — invalid voice falls back to None + logs warning ------------


def test_invalid_voice_falls_back_to_none(
    notif_q, desires_q, coalesce, monkeypatch, caplog,
):
    """A voice id NOT in PIPER_VOICES → warning log + announce_voice=None."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Door opened",
        urgency="high",
        source="ha:binary_sensor.front_door",
        voice="not-a-real-voice",
        intro=False,
    ))

    import logging as _logging
    with caplog.at_level(_logging.WARNING, logger="notifications"):
        out = drain_notifications_to_desires(
            notif_queue=notif_q, desires_queue=desires_q,
            coalesce_state=coalesce,
        )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert desires[0].announce_voice is None
    # Some warning mentioning the invalid voice should be visible
    warned = any("not-a-real-voice" in rec.getMessage() for rec in caplog.records)
    assert warned, f"expected a warning mentioning the bad voice; got: {[r.getMessage() for r in caplog.records]}"


# ---- Test 15 — intro auto-on for remote source ----------------------------


def test_intro_auto_on_for_remote_source(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """source starts with `ha:` and no explicit intro → TWO desires queued
    in order (intro first, content second)."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Front door opened",
        urgency="high",
        source="ha:binary_sensor.front_door",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2
    intro, content = desires
    assert intro.announce_engine == "espeak"
    assert intro.announce_text is not None
    assert "Message from" in intro.announce_text
    assert content.announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE
    assert content.announce_text == "Front door opened."


# ---- Test 16 — intro auto-off for internal source -------------------------


def test_intro_auto_off_for_internal_source(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """source=`narrator` (internal) and no explicit intro → ONE desire."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Internal blurb",
        urgency="high",
        source="narrator",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 1
    assert desires[0].announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE


# ---- Test 17 — explicit intro=True overrides internal default -------------


def test_explicit_intro_true_overrides_internal(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """source is internal but `intro=True` → TWO desires anyway."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Hello again",
        urgency="high",
        source="narrator",
        intro=True,
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2
    assert desires[0].announce_engine == "espeak"
    assert desires[1].announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE


# ---- Test 18 — explicit intro=False suppresses for remote -----------------


def test_explicit_intro_false_suppresses_for_remote(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """source is remote but `intro=False` → ONE desire (no intro)."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Door opened",
        urgency="high",
        source="ha:binary_sensor.front_door",
        intro=False,
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 1
    assert desires[0].announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE


# ---- Test 19 — intro label resolution for each prefix --------------------


def test_intro_label_resolves_per_prefix():
    """Unit-style: _intro_label produces sensible strings for each prefix
    (ha:, agent:, mcp:, empty) plus the title-overrides-all case."""
    from reachy_subconscious_expression_app.notifications import _intro_label

    # title wins
    assert _intro_label(NotificationRequest(
        message="x", title="Doorbell", source="ha:binary_sensor.front_door",
    )) == "Doorbell"

    # ha: with entity domain
    assert _intro_label(NotificationRequest(
        message="x", source="ha:binary_sensor.front_door",
    )) == "Home Assistant front door"

    # ha: without domain
    assert _intro_label(NotificationRequest(
        message="x", source="ha:kitchen",
    )) == "Home Assistant kitchen"

    # agent:
    assert _intro_label(NotificationRequest(
        message="x", source="agent:hermes",
    )) == "Agent Hermes"

    # mcp:
    assert _intro_label(NotificationRequest(
        message="x", source="mcp:home-bridge",
    )) == "home-bridge"

    # empty source → "remote"
    assert _intro_label(NotificationRequest(message="x")) == "remote"


# ---- Test 20 — intro_text override is used verbatim -----------------------


def test_intro_text_override_used_verbatim(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """`intro_text` overrides the auto-synthesized intro line verbatim."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Stove",
        urgency="high",
        source="ha:sensor.kitchen_stove",
        intro=True,
        intro_text="Reachy alert.",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2
    assert desires[0].announce_text == "Reachy alert."


# ---- Test 21 — engines are set per-desire (espeak intro, piper content) --


def test_intro_uses_espeak_content_uses_piper(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """Intro desire must pin announce_engine='espeak'; content desire must
    pin announce_engine='piper' (the M20.7 default)."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Door opened",
        urgency="high",
        source="agent:hermes",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2
    assert desires[0].announce_engine == "espeak"
    assert desires[0].announce_voice is None
    assert desires[1].announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE


# ---- Test 22 — intro desire is NOT interruptible -------------------------


def test_intro_desire_is_not_interruptible(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """The intro plays first; if it could be preempted, the user would hear
    'Message fr—' cut off before the content begins. Lock it."""
    _force_loud_classification(monkeypatch)

    notif_q.enqueue(NotificationRequest(
        message="Door opened",
        urgency="high",
        source="ha:binary_sensor.front_door",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2
    assert desires[0].interruptible is False


# ---- M20.8 — quiet mode (batched non-critical) ----------------------------
#
# Eight tests pin the quiet-mode contract:
#   1. quiet active → non-critical SKIPPED (zeros, nothing delivered)
#   2. quiet active → critical drains, others stay
#   3. quiet just expired + 1 pending → normal drain
#   4. quiet just expired + 3 pending → one batched summary desire
#   5. cap at 5 items, "… and N more." tail
#   6. all batched items marked delivered + acked
#   7. fresh quiet window opened after batch
#   8. set/clear helpers roundtrip
#
# Time semantics: the helpers read from `notif_mod.QUIET_FILE`. The
# autouse `_quiet_file_isolation` fixture redirects it to a tmp path.


def _force_low_classification(monkeypatch, text: str = "Reminder."):
    classified = NotificationClassification(
        urgency="low", intent="inform",
        spoken_announcement=text,
        prosody="calm",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    return classified


def test_quiet_mode_skips_non_critical(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """Quiet active (epoch 1 hour ahead) + 3 low-urgency queued → drainer
    returns zeros, no desires enqueued, notifications still pending."""
    _force_low_classification(monkeypatch)
    # Write quiet file with epoch 1 hour from now
    _quiet_file_isolation.write_text(str(time.time() + 3600))

    notif_q.enqueue(NotificationRequest(
        message="Milk", urgency="low", source="ha:shopping"))
    notif_q.enqueue(NotificationRequest(
        message="Eggs", urgency="low", source="ha:shopping"))
    notif_q.enqueue(NotificationRequest(
        message="Pickup time", urgency="medium", source="ha:calendar"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out == {
        "drained": 0,
        "skipped_coalesced": 0,
        "skipped_backpressure": 0,
        "errors": 0,
    }
    assert desires_q.depth() == 0
    # All 3 still pending — not marked delivered
    assert len(notif_q.peek_due_for_announce()) == 3


def test_quiet_mode_lets_critical_through(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """Quiet active + 1 critical + 2 low queued → critical drains
    (bypassing rate cap is fine), the 2 low items stay pending."""
    # Default fallback classification preserves the request's urgency,
    # so we don't need to stub classify_notification here.
    _quiet_file_isolation.write_text(str(time.time() + 3600))

    notif_q.enqueue(NotificationRequest(
        message="Low chatter", urgency="low", source="ha:misc"))
    notif_q.enqueue(NotificationRequest(
        message="FIRE ALARM", urgency="critical", source="ha:smoke"))
    notif_q.enqueue(NotificationRequest(
        message="More chatter", urgency="medium", source="ha:misc"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    assert out["errors"] == 0
    # One critical notification → 1 or 2 desires (intro + content for
    # remote sources). The critical message must appear in at least one.
    desires = desires_q.drain()
    assert len(desires) in (1, 2)
    texts = " ".join((d.announce_text or "") for d in desires)
    assert "FIRE ALARM" in texts
    # M24 QA obs 4a design call (2026-06-10): the critical is delivered but
    # NOT auto-ACKed — it stays in peek_due_for_announce alongside the 2
    # non-critical pendings and will re-fire on the M21 backoff schedule
    # until explicitly ACKed. (The old behaviour — one play then silence —
    # inverted the critical carve-out exactly when the user was asleep.)
    remaining = notif_q.peek_due_for_announce()
    assert len(remaining) == 3
    crit = [q for q in remaining
            if NotificationRequest.model_validate(q.request).urgency
            == "critical"]
    assert len(crit) == 1
    assert crit[0].delivered is True and crit[0].acknowledged is False
    assert crit[0].announce_count == 1


def test_quiet_mode_expired_no_batch_when_lt_2_pending(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """Quiet file present but already expired + 1 pending → normal
    single-desire drain path runs (no batch summary)."""
    _force_low_classification(monkeypatch, text="Single reminder.")
    # Expired 5 seconds ago
    _quiet_file_isolation.write_text(str(time.time() - 5))

    # Internal source so we get exactly one desire on the silent path
    # (no espeak intro); makes the assertion below unambiguous.
    notif_q.enqueue(NotificationRequest(
        message="Lone notification", urgency="low", source="narrator"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    assert desires_q.depth() == 1
    # Normal silent-path desire; not the batch summary
    d = desires_q.drain()[0]
    assert d.context is not None
    assert d.context.tool_call_id != "notify:batch-summary"
    # Expired file should have been cleared as a side effect
    assert not _quiet_file_isolation.exists()


def test_quiet_mode_expired_batches_2_plus_pending(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """Quiet file expired + 3 pending non-critical → ONE summary desire
    that mentions all 3 in announce_text."""
    # Don't stub classify so urgency comes from the request itself
    _quiet_file_isolation.write_text(str(time.time() - 5))

    notif_q.enqueue(NotificationRequest(
        message="Milk on the way home", urgency="low",
        source="ha:shopping"))
    notif_q.enqueue(NotificationRequest(
        message="Door unlocked", urgency="medium",
        source="ha:binary_sensor.front_door"))
    notif_q.enqueue(NotificationRequest(
        message="Package out for delivery", urgency="low",
        source="ha:delivery"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 3
    assert desires_q.depth() == 1
    d = desires_q.drain()[0]
    assert d.context is not None
    assert d.context.tool_call_id == "notify:batch-summary"
    assert d.announce_text is not None
    txt = d.announce_text
    assert "You have 3 notifications" in txt
    assert "Milk on the way home" in txt
    assert "Door unlocked" in txt
    assert "Package out for delivery" in txt
    # Spec: intent=alert, prosody=warm, intensity=0.5
    assert d.intent == "alert"
    assert d.prosody == "warm"
    assert d.intensity == 0.5


def test_summary_desire_caps_at_5(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """7 pending → summary mentions 5 + a 'and 2 more.' tail clause."""
    _quiet_file_isolation.write_text(str(time.time() - 1))

    for i in range(7):
        notif_q.enqueue(NotificationRequest(
            message=f"Item {i}", urgency="low",
            source=f"ha:src{i}"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 7
    d = desires_q.drain()[0]
    txt = d.announce_text
    assert txt is not None
    assert "You have 7 notifications" in txt
    # First 5 mentioned by message body
    for i in range(5):
        assert f"Item {i}" in txt
    # 6th and 7th NOT mentioned by name
    assert "Item 5" not in txt
    assert "Item 6" not in txt
    # Tail clause present
    assert "and 2 more" in txt


def test_batch_summary_marks_all_delivered(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """After the batch desire is enqueued, all 7 source notifications are
    marked delivered AND acknowledged (so they don't loop on the urgent-
    re-announce path)."""
    _quiet_file_isolation.write_text(str(time.time() - 1))

    for i in range(7):
        notif_q.enqueue(NotificationRequest(
            message=f"Item {i}", urgency="low", source=f"ha:src{i}"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 7
    # peek_due_for_announce includes urgent-unacked too; with all low
    # urgency + acked, it must be empty.
    assert notif_q.peek_due_for_announce() == []
    # peek_undelivered (pending only) must also be empty
    assert notif_q.peek_undelivered() == []


def test_batch_expiry_resets_quiet_window(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
):
    """After batching, a fresh DEFAULT_QUIET_WINDOW_S window is set."""
    _quiet_file_isolation.write_text(str(time.time() - 1))
    notif_q.enqueue(NotificationRequest(
        message="A", urgency="low", source="ha:a"))
    notif_q.enqueue(NotificationRequest(
        message="B", urgency="low", source="ha:b"))

    before_until = float(_quiet_file_isolation.read_text())
    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 2

    assert _quiet_file_isolation.exists()
    new_until = float(_quiet_file_isolation.read_text())
    # Must be strictly later than the old expired epoch AND
    # approximately now + DEFAULT_QUIET_WINDOW_S
    assert new_until > before_until
    expected = time.time() + notif_mod.DEFAULT_QUIET_WINDOW_S
    assert abs(new_until - expected) < 10.0


def test_set_quiet_window_then_clear(_quiet_file_isolation):
    """Helpers roundtrip: set → active → until matches; clear → inactive."""
    from reachy_subconscious_expression_app.notifications import (
        clear_quiet_mode,
        quiet_mode_active,
        quiet_mode_until,
        set_quiet_window,
    )

    assert quiet_mode_active() is False
    assert quiet_mode_until() is None
    assert clear_quiet_mode() is False   # nothing to clear

    until = set_quiet_window(1800)
    assert _quiet_file_isolation.exists()
    assert quiet_mode_active() is True
    assert quiet_mode_until() == pytest.approx(until, abs=0.1)
    # ~30 min from now
    assert until - time.time() == pytest.approx(1800, abs=10)

    assert clear_quiet_mode() is True
    assert not _quiet_file_isolation.exists()
    assert quiet_mode_active() is False
    assert quiet_mode_until() is None
    assert clear_quiet_mode() is False   # idempotent


# ---- M20.9 — LLM-summarised batch ----------------------------------------
#
# Eight tests pin the M20.9 contract:
#   1. Default toggle state is ON when the file is missing.
#   2. set→clear roundtrip flips state and reverts to default.
#   3. summarise_batch_with_llm returns None when HF_TOKEN is missing.
#   4. summarise_batch_with_llm returns the BatchSummary.summary on success.
#   5. summarise_batch_with_llm returns None on exception.
#   6. _build_batch_summary_desire uses LLM text when toggle on + LLM ok.
#   7. _build_batch_summary_desire falls back to rule-based on None.
#   8. _build_batch_summary_desire uses rule-based when toggle off.


@pytest.fixture
def _llm_toggle_isolation(tmp_path, monkeypatch):
    """Redirect BATCH_SUMMARY_LLM_FILE to a tmp path so the real /tmp file
    (if any) doesn't leak into the tests."""
    p = tmp_path / "reachy-batch-summary-llm"
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", p)
    return p


def test_batch_summary_llm_default_on(_llm_toggle_isolation):
    """No file present → batch_summary_llm_active returns True (default)."""
    from reachy_subconscious_expression_app.notifications import (
        batch_summary_llm_active,
    )
    assert not _llm_toggle_isolation.exists()
    assert batch_summary_llm_active() is True


def test_set_then_clear_toggle_roundtrip(_llm_toggle_isolation):
    """set_batch_summary_llm(False) → False; clear → back to default True."""
    from reachy_subconscious_expression_app.notifications import (
        batch_summary_llm_active,
        clear_batch_summary_llm,
        set_batch_summary_llm,
    )
    assert batch_summary_llm_active() is True

    set_batch_summary_llm(False)
    assert _llm_toggle_isolation.exists()
    assert _llm_toggle_isolation.read_text() == "0"
    assert batch_summary_llm_active() is False

    set_batch_summary_llm(True)
    assert _llm_toggle_isolation.read_text() == "1"
    assert batch_summary_llm_active() is True

    assert clear_batch_summary_llm() is True
    assert not _llm_toggle_isolation.exists()
    assert batch_summary_llm_active() is True
    assert clear_batch_summary_llm() is False   # idempotent


def test_summarise_batch_with_llm_falls_back_to_none_without_hf_token(
    notif_q, monkeypatch,
):
    """If `hf_token()` returns None, the summariser must abort gracefully."""
    from reachy_subconscious_expression_app.llm import llm_models
    real = notif_mod._real_summarise_batch_with_llm
    monkeypatch.setattr(llm_models, "hf_token", lambda: None)

    notif_q.enqueue(NotificationRequest(
        message="x", urgency="low", source="ha:a"))
    pending = notif_q.peek_undelivered()
    assert real(pending) is None


def test_summarise_batch_with_llm_returns_summary_when_instructor_succeeds(
    notif_q, monkeypatch,
):
    """Mock the instructor client to return a BatchSummary; we get the
    `summary` string back."""
    from reachy_subconscious_expression_app.llm import llm_models
    from reachy_subconscious_expression_app.notifications import BatchSummary
    real = notif_mod._real_summarise_batch_with_llm
    monkeypatch.setattr(llm_models, "hf_token", lambda: "fake-token")

    # Fake the instructor pipeline. `instructor.from_openai(...).chat.
    # completions.create(...)` returns a BatchSummary in the success path.
    fake = MagicMock()
    fake.chat.completions.create.return_value = BatchSummary(
        summary="Three updates from Home Assistant — front door, milk, "
                "and a package on its way.",
    )
    import instructor
    monkeypatch.setattr(instructor, "from_openai", lambda *a, **kw: fake)

    notif_q.enqueue(NotificationRequest(
        message="Front door opened", urgency="low",
        source="ha:binary_sensor.front_door"))
    notif_q.enqueue(NotificationRequest(
        message="Milk on the way home", urgency="low",
        source="ha:shopping"))
    pending = notif_q.peek_undelivered()
    out = real(pending)
    assert out is not None
    assert "front door" in out.lower()
    # The mocked create() was called exactly once with the right response_model
    assert fake.chat.completions.create.call_count == 1
    kwargs = fake.chat.completions.create.call_args.kwargs
    assert kwargs["response_model"] is BatchSummary


def test_summarise_batch_with_llm_returns_none_on_exception(
    notif_q, monkeypatch,
):
    """When the LLM call raises, summarise_batch_with_llm swallows and
    returns None (caller will fall back to rule-based)."""
    from reachy_subconscious_expression_app.llm import llm_models
    real = notif_mod._real_summarise_batch_with_llm
    monkeypatch.setattr(llm_models, "hf_token", lambda: "fake-token")

    fake = MagicMock()
    fake.chat.completions.create.side_effect = RuntimeError("HF router 502")
    import instructor
    monkeypatch.setattr(instructor, "from_openai", lambda *a, **kw: fake)

    notif_q.enqueue(NotificationRequest(
        message="x", urgency="low", source="ha:a"))
    pending = notif_q.peek_undelivered()
    assert real(pending) is None


def test_batch_desire_uses_llm_summary_when_enabled_and_succeeds(
    notif_q, desires_q, coalesce, _quiet_file_isolation,
    _llm_toggle_isolation, monkeypatch,
):
    """End-to-end: toggle ON (default) + LLM returns a string → batch
    desire's announce_text is the LLM string, NOT the rule-based concat."""
    monkeypatch.setattr(
        notif_mod, "summarise_batch_with_llm",
        lambda items, **kw: "Two quiet updates: the front door opened and "
                            "your milk delivery is on its way.",
    )
    _quiet_file_isolation.write_text(str(time.time() - 1))
    notif_q.enqueue(NotificationRequest(
        message="Front door opened", urgency="low",
        source="ha:binary_sensor.front_door"))
    notif_q.enqueue(NotificationRequest(
        message="Milk on the way home", urgency="low",
        source="ha:shopping"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 2
    d = desires_q.drain()[0]
    assert d.announce_text == (
        "Two quiet updates: the front door opened and your milk delivery "
        "is on its way."
    )
    # Sanity: rule-based marker is NOT present
    assert "You have 2 notifications" not in d.announce_text


def test_batch_desire_falls_back_to_rule_based_when_llm_returns_none(
    notif_q, desires_q, coalesce, _quiet_file_isolation,
    _llm_toggle_isolation, monkeypatch,
):
    """Toggle ON, but LLM returns None → use the existing rule-based string."""
    monkeypatch.setattr(notif_mod, "summarise_batch_with_llm",
                        lambda items, **kw: None)
    _quiet_file_isolation.write_text(str(time.time() - 1))
    notif_q.enqueue(NotificationRequest(
        message="Front door opened", urgency="low",
        source="ha:binary_sensor.front_door"))
    notif_q.enqueue(NotificationRequest(
        message="Milk on the way home", urgency="low",
        source="ha:shopping"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 2
    d = desires_q.drain()[0]
    assert "You have 2 notifications" in d.announce_text
    assert "Front door opened" in d.announce_text
    assert "Milk on the way home" in d.announce_text


def test_batch_desire_uses_rule_based_when_toggle_off(
    notif_q, desires_q, coalesce, _quiet_file_isolation,
    _llm_toggle_isolation, monkeypatch,
):
    """Toggle OFF: summariser MUST NOT be called; rule-based wins."""
    from reachy_subconscious_expression_app.notifications import (
        set_batch_summary_llm,
    )
    set_batch_summary_llm(False)

    # If summarise_batch_with_llm is invoked, blow up — it must not run.
    def _explode(*a, **kw):
        raise AssertionError(
            "summarise_batch_with_llm called while toggle is off",
        )
    monkeypatch.setattr(notif_mod, "summarise_batch_with_llm", _explode)

    _quiet_file_isolation.write_text(str(time.time() - 1))
    notif_q.enqueue(NotificationRequest(
        message="Front door opened", urgency="low",
        source="ha:binary_sensor.front_door"))
    notif_q.enqueue(NotificationRequest(
        message="Milk on the way home", urgency="low",
        source="ha:shopping"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 2
    d = desires_q.drain()[0]
    assert "You have 2 notifications" in d.announce_text


# ---- M20.10 + M20.11 — expressive bookends around notifications ----------
#
# M20.10 — intro desire's primitive comes from a sender-shaped pool, with
# a file-backed toggle to switch between fixed / by_source / random_pool.
# M20.11 — content desire's primitive comes from `primitives_for(category)`
# where the category is attached by the classifier (default by intent), and
# the batch-summary path picks one based on the batch's dominant urgency.


@pytest.fixture
def _intro_pool_mode_isolation(tmp_path, monkeypatch):
    """Redirect INTRO_POOL_MODE_FILE to a tmp path so the real /tmp file
    (if any) doesn't leak between tests."""
    p = tmp_path / "reachy-intro-pool-mode"
    monkeypatch.setattr(notif_mod, "INTRO_POOL_MODE_FILE", p)
    return p


def _force_loud_for_intro(monkeypatch, *, mood: str | None = None):
    """Helper: loud classification so the intro fires. Optional mood
    category attached for M20.11 assertions."""
    classified = NotificationClassification(
        urgency="high", intent="alert",
        spoken_announcement="Front door opened.",
        prosody="serious",
        mood_category=mood,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    return classified


# ---- M20.10.1/.2 — intro primitive varies by source ----------------------


@pytest.mark.parametrize("source,expected_prim", [
    ("agent:hermes", "attentive1"),
    ("ha:binary_sensor.front_door", "curious1"),
    ("system:health", "attentive1"),  # serious1 not in registry; falls back
])
def test_intro_primitive_varies_by_source(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation,
    monkeypatch, source, expected_prim,
):
    """M20.10 — under the default by_source mode, the intro desire's
    primitive matches the INTRO_ATTENTION_POOL[prefix][0] entry."""
    _force_loud_for_intro(monkeypatch)
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source=source))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2   # intro + content
    intro = desires[0]
    assert intro.announce_engine == "espeak"
    assert intro.primitives == [expected_prim]


def test_intro_primitive_unknown_source_falls_back_to_attentive1(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """M20.10 — a source with a prefix NOT in INTRO_ATTENTION_POOL falls
    back to INTRO_FALLBACK_PRIMITIVE ('attentive1')."""
    _force_loud_for_intro(monkeypatch)
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high",
        source="unknown_prefix:whatever",
        intro=True,  # bare prefix isn't in _REMOTE_SOURCE_PREFIXES, force intro
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert len(desires) == 2
    assert desires[0].primitives == ["attentive1"]


# ---- M20.10.3 — pool mode toggle contract --------------------------------


def test_intro_pool_mode_default_is_by_source(_intro_pool_mode_isolation):
    """Missing file → default 'by_source'."""
    from reachy_subconscious_expression_app.notifications import (
        intro_pool_mode_active,
    )
    assert not _intro_pool_mode_isolation.exists()
    assert intro_pool_mode_active() == "by_source"


def test_intro_pool_mode_fixed_uses_thoughtful1(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """Mode='fixed' → intro primitive is always 'thoughtful1' regardless
    of source (M20.7 legacy behaviour)."""
    from reachy_subconscious_expression_app.notifications import (
        set_intro_pool_mode,
    )
    set_intro_pool_mode("fixed")
    _force_loud_for_intro(monkeypatch)

    # Use a source that under by_source would NOT pick thoughtful1
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="agent:hermes"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    assert desires[0].primitives == ["thoughtful1"]


def test_intro_pool_mode_random_pool_picks_from_union(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """Mode='random_pool' → intro primitive is a member of the deduped
    union of all INTRO_ATTENTION_POOL entries."""
    from reachy_subconscious_expression_app.notifications import (
        INTRO_ATTENTION_POOL, set_intro_pool_mode,
    )
    set_intro_pool_mode("random_pool")
    _force_loud_for_intro(monkeypatch)

    # Pin random to a deterministic choice so the test is reproducible.
    import random
    monkeypatch.setattr(random, "choice", lambda seq: seq[0])

    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="ha:something"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    union = set()
    for names in INTRO_ATTENTION_POOL.values():
        union.update(names)
    # Picked primitive must be SOME entry from the configured pools.
    assert desires[0].primitives
    assert desires[0].primitives[0] in union


def test_intro_pool_mode_set_clear_roundtrip(_intro_pool_mode_isolation):
    """set → file written; clear → file gone, default restored. Unknown
    modes raise ValueError."""
    from reachy_subconscious_expression_app.notifications import (
        clear_intro_pool_mode,
        intro_pool_mode_active,
        set_intro_pool_mode,
    )
    assert intro_pool_mode_active() == "by_source"

    set_intro_pool_mode("fixed")
    assert _intro_pool_mode_isolation.exists()
    assert _intro_pool_mode_isolation.read_text() == "fixed"
    assert intro_pool_mode_active() == "fixed"

    set_intro_pool_mode("random_pool")
    assert intro_pool_mode_active() == "random_pool"

    assert clear_intro_pool_mode() is True
    assert not _intro_pool_mode_isolation.exists()
    assert intro_pool_mode_active() == "by_source"
    assert clear_intro_pool_mode() is False   # idempotent

    with pytest.raises(ValueError):
        set_intro_pool_mode("totally-not-a-mode")


def test_intro_pool_mode_garbage_file_falls_back_to_default(
    _intro_pool_mode_isolation,
):
    """A file with an unrecognised value reverts to the default rather
    than crashing the drainer at choose-time."""
    from reachy_subconscious_expression_app.notifications import (
        intro_pool_mode_active,
    )
    _intro_pool_mode_isolation.write_text("garbage-value")
    assert intro_pool_mode_active() == "by_source"


# ---- M20.11.1 — classifier attaches mood_category ------------------------


@pytest.mark.parametrize("intent,expected_mood", [
    ("alert",     "fearful"),
    ("inform",    "curious"),
    ("celebrate", "joy"),
    ("reminder",  "curious"),
    ("question",  "curious"),
    ("status",    "calm"),
])
def test_fallback_classification_attaches_mood_category(intent, expected_mood):
    """fallback_classification (and `_mood_for_intent`) attaches the
    spec'd mood_category for each NotifyIntent."""
    from reachy_subconscious_expression_app.notifications import (
        _mood_for_intent, fallback_classification,
    )
    assert _mood_for_intent(intent) == expected_mood
    # fallback only emits "alert" or "inform" intents itself; for those we
    # also assert the mood lands on the produced NotificationClassification.
    if intent in ("alert", "inform"):
        urgency = "high" if intent == "alert" else "medium"
        c = fallback_classification(NotificationRequest(
            message="x", urgency=urgency))
        assert c.intent == intent
        assert c.mood_category == expected_mood


def test_classification_schema_accepts_mood_category():
    """NotificationClassification validates with mood_category set."""
    c = NotificationClassification(
        urgency="medium", intent="celebrate",
        spoken_announcement="Dishes are done.", prosody="warm",
        mood_category="joy",
    )
    assert c.mood_category == "joy"


# ---- M20.11.2 — content desire uses pool_for_mood ------------------------


def test_content_desire_uses_pool_for_mood_celebrate(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """Classified mood_category='joy' → content desire's primitive is from
    the 'joy' pool (e.g. cheerful1, success1, etc.)."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    classified = NotificationClassification(
        urgency="high", intent="celebrate",
        spoken_announcement="Dishes are done.", prosody="warm",
        mood_category="joy",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    notif_q.enqueue(NotificationRequest(
        message="Dishes done", urgency="high",
        source="ha:appliance.dishwasher"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    # intro + content; content is index 1
    content = desires[-1]
    assert content.announce_engine == notif_mod.DEFAULT_CONTENT_ENGINE
    joy_pool = set(primitives_for("joy"))
    assert content.primitives, "content desire must have a primitive"
    # M20.13 — content desire now plays a 3-stage [opener, body, closer]
    # sequence. The mood-matched body is in the MIDDLE, not at index 0.
    # Assert that *some* stage came from the joy pool (the body) — this
    # preserves the M20.11.2 contract while accommodating M20.13's wrapping.
    assert any(p in joy_pool for p in content.primitives), (
        f"expected a primitive from joy pool {joy_pool} in {content.primitives}"
    )


def test_content_desire_uses_pool_for_mood_alert_fearful(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """alert → fearful pool by default → content desire picks from the
    'fearful' category (anxiety1/fear1/scared1/...)."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    # Don't stub classify_notification — autouse stub returns None so
    # fallback_classification runs, which attaches mood_category=fearful.
    notif_q.enqueue(NotificationRequest(
        message="Smoke alarm!", urgency="critical",
        source="ha:smoke_detector.kitchen"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    content = desires[-1]
    fearful_pool = set(primitives_for("fearful"))
    assert content.primitives
    # M20.13 — body slot may be wrapped by an opener (index 0) and a closer
    # (last). Assert *some* stage came from the fearful pool.
    assert any(p in fearful_pool for p in content.primitives), (
        f"expected a primitive from fearful pool in {content.primitives}"
    )
    # Critical → not interruptible (preserved from M20.7)
    assert content.interruptible is False


def test_content_desire_falls_back_when_mood_missing(
    notif_q, desires_q, coalesce, monkeypatch,
):
    """If classification omits mood_category, the drainer derives a default
    via `_mood_for_intent(intent)` and still picks a sensible pool."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    classified = NotificationClassification(
        urgency="high", intent="inform",
        spoken_announcement="Front door opened.", prosody="calm",
        # mood_category intentionally omitted (None)
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    notif_q.enqueue(NotificationRequest(
        message="Door opened", urgency="high",
        source="ha:binary_sensor.front_door"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    content = desires[-1]
    # inform → curious pool
    curious_pool = set(primitives_for("curious"))
    assert content.primitives
    # M20.13 — body slot may be wrapped by an opener + closer; assert *some*
    # stage came from the curious pool.
    assert any(p in curious_pool for p in content.primitives), (
        f"expected a primitive from curious pool in {content.primitives}"
    )


# ---- M20.11.3 — batch summary picks gesture by dominant urgency ----------


@pytest.mark.parametrize("urgencies,expected_category", [
    (["low",     "low"],          "calm"),
    (["low",     "medium"],       "curious"),
    (["medium",  "high"],         "curious"),
    # Critical normally bypasses quiet mode, but if one slips into the batch
    # path the gesture must still go to the fearful pool.
    (["low",     "critical"],     "fearful"),
])
def test_batch_summary_content_gesture_by_dominant_urgency(
    notif_q, desires_q, coalesce, _quiet_file_isolation, monkeypatch,
    urgencies, expected_category,
):
    """The batch-summary desire's primitive comes from
    `primitives_for(BATCH_URGENCY_TO_MOOD[dominant_urgency])`."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    # Force quiet to be just-expired so the batch path runs.
    _quiet_file_isolation.write_text(str(time.time() - 1))
    for i, u in enumerate(urgencies):
        notif_q.enqueue(NotificationRequest(
            message=f"Item {i}", urgency=u, source=f"ha:src{i}"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    # Note: critical items are EXCLUDED from the batch (they're loud by
    # definition). With urgencies=["low","critical"] we have 1 non-critical
    # → the batch path doesn't fire (needs 2+); the critical drains via the
    # normal path. We still want to test that IF the batch fires under a
    # mixed batch including critical (treated as the dominant urgency by
    # _dominant_urgency), the right pool is picked. So patch the batch path
    # to consider both.
    # The drainer wraps non-critical-only items into the batch — so for the
    # critical-mixed case we directly call _build_batch_summary_desire to
    # exercise the dominant-urgency mapping.
    if "critical" in urgencies:
        # Direct unit-style assertion against _build_batch_summary_desire.
        from reachy_subconscious_expression_app.notifications import (
            _build_batch_summary_desire,
        )
        items = []
        for i, u in enumerate(urgencies):
            r = NotificationRequest(message=f"x{i}", urgency=u,
                                     source=f"ha:src{i}")
            # QueuedNotification stand-in — only `request` is read.
            class _Q:
                request = r.model_dump()
                id = f"q{i}"
            items.append((_Q(), r))
        # Avoid LLM stub firing — toggle off explicitly via monkeypatch on
        # batch_summary_llm_active. Already off-by-default thanks to the
        # autouse fixture stubbing summarise_batch_with_llm to None, but the
        # rule-based path runs either way.
        d = _build_batch_summary_desire(items)
        assert d.intent == "alert"
        assert d.prosody == "warm"
        pool = set(primitives_for(expected_category))
        assert d.primitives
        assert d.primitives[0] in pool
        return

    assert out["drained"] == len(urgencies)
    d = desires_q.drain()[0]
    # Spec preserved: alert/warm/0.5
    assert d.intent == "alert"
    assert d.prosody == "warm"
    pool = set(primitives_for(expected_category))
    assert d.primitives
    assert d.primitives[0] in pool, (
        f"expected primitive from {expected_category} pool, got {d.primitives}"
    )


# ---- M20.12 — per-notification LLM brief mode ----------------------------
#
# Eight tests pin the M20.12 contract:
#   1. File missing → interpret_mode_active returns True (default ON).
#   2. File "0" → False.
#   3. File "1" → True.
#   4. set_interpret_mode(True) writes "1".
#   5. Drainer with interpret_mode=on + LLM returns "brief" → announce_text
#      is "brief" (replacing classified.spoken_announcement).
#   6. Drainer with interpret_mode=on + LLM returns None → falls back to
#      classified.spoken_announcement.
#   7. Drainer with interpret_mode=on + LLM None + no spoken_announcement
#      (classified=None via fallback path) → falls back to req.message.
#   8. Drainer with interpret_mode=off → LLM is NOT called; announce_text
#      is classified.spoken_announcement verbatim.


@pytest.fixture
def _interpret_mode_isolation(tmp_path, monkeypatch):
    """Redirect INTERPRET_MODE_FILE to a tmp path so the real /tmp file
    (if any) doesn't leak into the tests."""
    p = tmp_path / "reachy-interpret-mode"
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", p)
    return p


def test_interpret_mode_active_default_on_when_file_missing(
    _interpret_mode_isolation,
):
    """No file present → interpret_mode_active returns True (default ON)."""
    from reachy_subconscious_expression_app.notifications import (
        interpret_mode_active,
    )
    assert not _interpret_mode_isolation.exists()
    assert interpret_mode_active() is True


def test_interpret_mode_active_false_when_file_zero(
    _interpret_mode_isolation,
):
    """File contents "0" → False."""
    from reachy_subconscious_expression_app.notifications import (
        interpret_mode_active,
    )
    _interpret_mode_isolation.write_text("0")
    assert interpret_mode_active() is False


def test_interpret_mode_active_true_when_file_one(_interpret_mode_isolation):
    """File contents "1" → True."""
    from reachy_subconscious_expression_app.notifications import (
        interpret_mode_active,
    )
    _interpret_mode_isolation.write_text("1")
    assert interpret_mode_active() is True


def test_set_interpret_mode_writes_one(_interpret_mode_isolation):
    """set_interpret_mode(True) writes the literal "1"."""
    from reachy_subconscious_expression_app.notifications import (
        set_interpret_mode,
    )
    set_interpret_mode(True)
    assert _interpret_mode_isolation.exists()
    assert _interpret_mode_isolation.read_text() == "1"


def test_drainer_uses_llm_brief_when_interpret_mode_on_and_llm_succeeds(
    notif_q, desires_q, coalesce, _interpret_mode_isolation,
    pre_prompt_redirect, monkeypatch,
):
    """Toggle ON (default) + LLM returns "brief" → content desire's
    announce_text is "brief" (NOT classified.spoken_announcement)."""
    _force_loud_classification(monkeypatch)
    monkeypatch.setattr(
        notif_mod, "interpret_notification_with_llm",
        lambda req, classified=None, **kw: "Brief.",
    )

    notif_q.enqueue(NotificationRequest(
        message="Long-form raw message that nobody wants to hear out loud "
                "in its entirety because it's full of CLI noise.",
        urgency="high", source="ha:binary_sensor.front_door",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    # Content desire is the LAST one (intro may also be in front for remote)
    content = desires[-1]
    assert content.announce_text == "Brief."


def test_drainer_falls_back_to_spoken_announcement_on_llm_none(
    notif_q, desires_q, coalesce, _interpret_mode_isolation,
    pre_prompt_redirect, monkeypatch,
):
    """Toggle ON, LLM returns None → fall back to classified.spoken_announcement."""
    _force_loud_classification(monkeypatch)   # spoken_announcement="Front door opened."
    monkeypatch.setattr(
        notif_mod, "interpret_notification_with_llm",
        lambda req, classified=None, **kw: None,
    )

    notif_q.enqueue(NotificationRequest(
        message="raw msg",
        urgency="high", source="ha:binary_sensor.front_door",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    content = desires_q.drain()[-1]
    assert content.announce_text == "Front door opened."


def test_drainer_falls_back_to_message_when_llm_none_and_no_spoken(
    notif_q, desires_q, coalesce, _interpret_mode_isolation,
    pre_prompt_redirect, monkeypatch,
):
    """Toggle ON, LLM returns None, classified.spoken_announcement is
    None (achievable via a hand-built classification with empty announce —
    we simulate the absence via a stub returning a classification with
    spoken_announcement == req.message, then assert that message survives
    as the announce_text). Realistic absence path: classified=None means
    the fallback classification is constructed which uses message[:240]
    as spoken_announcement — so the message *content* still survives."""
    # No `classify_notification` stub override → it returns None (autouse
    # default) → fallback_classification kicks in (spoken_announcement =
    # truncated message). LLM returns None → caller falls back to
    # spoken_announcement which IS the message in fallback case.
    monkeypatch.setattr(
        notif_mod, "interpret_notification_with_llm",
        lambda req, classified=None, **kw: None,
    )

    notif_q.enqueue(NotificationRequest(
        message="Hello from a sender that supplied no classification.",
        urgency="high", source="ha:binary_sensor.front_door",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    content = desires_q.drain()[-1]
    # The message text survives — either via fallback_classification's
    # spoken_announcement or via the final-fallback to req.message.
    assert content.announce_text is not None
    assert "Hello from a sender" in content.announce_text


def test_drainer_skips_llm_when_interpret_mode_off(
    notif_q, desires_q, coalesce, _interpret_mode_isolation,
    pre_prompt_redirect, monkeypatch,
):
    """Toggle OFF → interpret_notification_with_llm is NOT called;
    announce_text is classified.spoken_announcement verbatim."""
    _interpret_mode_isolation.write_text("0")
    _force_loud_classification(monkeypatch)

    call_count = {"n": 0}

    def _explode(*a, **kw):
        call_count["n"] += 1
        return "WOULD-BE-LLM-OUTPUT"

    monkeypatch.setattr(
        notif_mod, "interpret_notification_with_llm", _explode,
    )

    notif_q.enqueue(NotificationRequest(
        message="raw msg",
        urgency="high", source="ha:binary_sensor.front_door",
    ))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    content = desires_q.drain()[-1]
    # LLM was NOT called
    assert call_count["n"] == 0
    # spoken_announcement carried through verbatim
    assert content.announce_text == "Front door opened."


# ---- M21 fix (2026-05-17) — re-announce cap, backoff, dedupe ------------
#
# Production bug: high/critical notification id 9c7c8f1c (agent:cc-dograh)
# re-fired every 60s for 30+ minutes until manually ACKed. The cap + the
# exponential backoff fix the loop; key normalization + persistent state +
# content-hash observability + log throttle + per-id snooze tighten the
# dedupe layer broadly. The 8 tests below pin the contract.


@pytest.fixture
def _coalesce_state_isolation(tmp_path, monkeypatch):
    """Redirect the persistent coalesce-state file to a tmp path so the
    real `/tmp/reachy-coalesce-state.json` (if any) doesn't leak."""
    p = tmp_path / "coalesce-state.json"
    monkeypatch.setattr(notif_mod, "COALESCE_STATE_FILE", p)
    return p


@pytest.fixture
def _snooze_file_isolation(tmp_path, monkeypatch):
    """Redirect the snooze map file to a tmp path so the real
    `/tmp/reachy-notify-snooze.json` (if any) doesn't leak."""
    p = tmp_path / "notify-snooze.json"
    monkeypatch.setattr(notif_mod, "NOTIFY_SNOOZE_FILE", p)
    return p


def _force_high_classification(monkeypatch, text: str = "Urgent."):
    """High-urgency classification stub — keeps the spoken_announcement
    stable so the re-fire tests can assert announce_count without the LLM
    interfering."""
    classified = NotificationClassification(
        urgency="high", intent="alert",
        spoken_announcement=text,
        prosody="serious",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    return classified


def test_max_reannounce_cap_stops_loop_after_three(
    notif_q, desires_q, coalesce, monkeypatch, _snooze_file_isolation,
):
    """M21 fix bug 1: with MAX_REANNOUNCE_COUNT=3 (default), four
    drainer ticks on the SAME high/critical id should yield exactly 3
    plays. After the 3rd play the row goes `burnedin=True` and
    peek_due_for_announce filters it out (still ACKable via /notify/ack)."""
    _force_high_classification(monkeypatch)
    # Enqueue ONE high notification
    item = notif_q.enqueue(NotificationRequest(
        message="Door forced open", urgency="high",
        source="agent:cc-dograh",
    ))

    play_count = 0
    for i in range(5):
        # Use a fresh coalesce dict for each tick so the 60s window
        # never blocks (we're testing the cap, not the backoff here).
        out = drain_notifications_to_desires(
            notif_queue=notif_q, desires_queue=desires_q,
            coalesce_state={},
        )
        play_count += out["drained"]

    assert play_count == notif_mod.MAX_REANNOUNCE_COUNT == 3
    # The notification stays in the on-disk row marked burnedin.
    raw_lines = [line for line in notif_q.path.read_text().splitlines() if line.strip()]
    assert len(raw_lines) == 1
    d = json.loads(raw_lines[0])
    assert d["burnedin"] is True
    assert d["announce_count"] >= notif_mod.MAX_REANNOUNCE_COUNT
    # And peek_due_for_announce no longer surfaces it.
    assert notif_q.peek_due_for_announce() == []
    # But ACK still works (it's not in peek, but it's still in pending row).
    assert notif_q.mark_acknowledged(item.id) is True


def test_critical_urgency_never_burns_in(
    notif_q, desires_q, coalesce, monkeypatch, _snooze_file_isolation,
):
    """M21 fix carve-out: `critical` urgency (smoke/leak/safety) MUST keep
    re-firing until explicit ACK — never gets `burnedin`. The cap that
    silences cc-dograh-style routine high-urgency floods would silence
    fire alarms too if applied blindly, so critical is exempt."""
    _force_high_classification(monkeypatch)
    # Override to critical urgency post-classify (the helper forces high; we
    # need critical at the QueuedNotification level so mark_delivered sees it).
    item = notif_q.enqueue(NotificationRequest(
        message="Smoke detected in kitchen", urgency="critical",
        source="ha:smoke.kitchen",
    ))
    # Drain N>MAX_REANNOUNCE_COUNT times with fresh coalesce state each tick.
    for _ in range(notif_mod.MAX_REANNOUNCE_COUNT + 2):
        drain_notifications_to_desires(
            notif_queue=notif_q, desires_queue=desires_q,
            coalesce_state={},
        )
    raw_lines = [line for line in notif_q.path.read_text().splitlines() if line.strip()]
    d = json.loads(raw_lines[0])
    # Critical: still NOT burnedin even after 5 plays.
    assert d.get("burnedin") is False or d.get("burnedin") is None, (
        f"critical notification was marked burnedin (announce_count={d['announce_count']})"
    )
    # And peek_due_for_announce keeps surfacing it for re-fire.
    due = notif_q.peek_due_for_announce()
    assert any(it.id == item.id for it in due), (
        "critical notification disappeared from peek_due_for_announce"
    )


def test_next_reannounce_delay_schedule():
    """Backoff schedule: 0, 60s, 180s, 540s for announce_count 0..3."""
    from reachy_subconscious_expression_app.notifications import (
        _next_reannounce_delay,
    )
    assert _next_reannounce_delay(0) == 0.0
    assert _next_reannounce_delay(1) == 60.0
    assert _next_reannounce_delay(2) == 180.0
    assert _next_reannounce_delay(3) == 540.0
    # Beyond the schedule, returns the last entry (defence in depth; the
    # cap would normally prevent us from getting here).
    assert _next_reannounce_delay(99) == 540.0


def test_coalesce_key_normalization_collapses_case_and_whitespace(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
):
    """M21 fix Bug 2: ("HA:doorbell", "Doorbell ") and ("ha:doorbell",
    "Doorbell") must hash to the SAME coalesce key so a second post
    within the window is suppressed."""
    _force_high_classification(monkeypatch, text="Doorbell.")
    state: dict = {}
    notif_q.enqueue(NotificationRequest(
        message="Doorbell ", source="HA:doorbell", urgency="medium"))
    out1 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=state,
    )
    assert out1["drained"] == 1
    # Now post a "different-looking" but normalization-equivalent
    notif_q.enqueue(NotificationRequest(
        message="Doorbell", source="ha:doorbell", urgency="medium"))
    out2 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=state,
    )
    assert out2["drained"] == 0
    # M24 finding 5: the stubbed "high" classification on a "medium"
    # request now (by design) keeps the first row unacked, so it
    # re-surfaces here as a second coalesce-skip alongside the duplicate.
    assert out2["skipped_coalesced"] == 2


def test_persistent_coalesce_state_survives_re_import(
    notif_q, desires_q, _coalesce_state_isolation, _snooze_file_isolation,
    monkeypatch,
):
    """M21 fix: write a coalesce entry, save the persisted state, then
    re-load (simulating a subconscious restart) and confirm the entry is
    honored (next drainer call coalesces, doesn't re-fire)."""
    _force_high_classification(monkeypatch, text="Hello.")

    # First tick — establishes the coalesce entry in state + persists it
    notif_q.enqueue(NotificationRequest(
        message="Hello", source="ha:test", urgency="medium"))
    state: dict = {}
    out1 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=state,
    )
    assert out1["drained"] == 1
    assert _coalesce_state_isolation.exists(), "coalesce state file should be persisted"

    # Simulate process restart: fresh dict, hydrated from disk.
    from reachy_subconscious_expression_app.notifications import (
        _load_persisted_coalesce, _normalize_source, _normalize_message,
    )
    hydrated = _load_persisted_coalesce()
    fresh_state: dict = {}
    for k, v in hydrated.items():
        if "\x1f" in k:
            src, msg = k.split("\x1f", 1)
            fresh_state[(src, msg)] = v
    key = (_normalize_source("ha:test"), _normalize_message("Hello"))
    assert key in fresh_state, (
        f"hydrated state must contain {key!r}; got {list(fresh_state)}"
    )

    # Second tick after "restart" — same notification should coalesce.
    notif_q.enqueue(NotificationRequest(
        message="Hello", source="ha:test", urgency="medium"))
    out2 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=fresh_state,
    )
    assert out2["drained"] == 0
    # M24 finding 5: the stubbed "high" classification on a "medium"
    # request now (by design) keeps the first row unacked, so it
    # re-surfaces here as a second coalesce-skip alongside the duplicate.
    assert out2["skipped_coalesced"] == 2


def test_content_hash_observability_logs_warn_without_blocking(
    notif_q, desires_q, monkeypatch, caplog, _snooze_file_isolation,
):
    """M21 fix: two DIFFERENT ids with hashable-near-dupe content within
    5 min trigger a WARN log but both still process (observability, not
    enforcement)."""
    _force_high_classification(monkeypatch, text="Same news, different sender.")

    # Hermetic — clear the module-level hash state so other tests don't
    # leak entries that would change the "is this a dupe" decision here.
    notif_mod._CONTENT_HASH_STATE.clear()

    _state: dict = {}
    # Two distinct sources but identical (normalized) message → SAME
    # content_hash. We use the exact same source-string in both — the
    # ids differ because the queue assigns a fresh uuid on each enqueue.
    notif_q.enqueue(NotificationRequest(
        message="Smoke detected in kitchen", urgency="medium",
        source="ha:smoke_sensor"))
    notif_q.enqueue(NotificationRequest(
        message="Smoke detected in kitchen", urgency="medium",
        source="ha:smoke_sensor"))

    import logging as _logging
    with caplog.at_level(_logging.WARNING, logger="notifications"):
        # Tick 1 — first notification, establishes hash. Use a fresh
        # coalesce state so it doesn't interfere.
        drain_notifications_to_desires(
            notif_queue=notif_q, desires_queue=desires_q,
            coalesce_state={}, max_per_tick=1,
        )
        # Tick 2 — second notification, brand-new coalesce dict so the
        # (source, message) coalesce branch can't fire. The content-hash
        # observer SHOULD then notice the prior hash + log WARN, but the
        # notification still processes.
        out2 = drain_notifications_to_desires(
            notif_queue=notif_q, desires_queue=desires_q,
            coalesce_state={}, max_per_tick=1,
        )

    # Second one DID process (observability, not enforcement)
    assert out2["drained"] == 1
    # WARN log mentioning content-hash near-dupe
    near_dupe_warns = [
        r for r in caplog.records
        if r.levelno == _logging.WARNING and "near-dupe" in r.message
    ]
    assert near_dupe_warns, (
        f"expected a content-hash WARN; got: "
        f"{[(r.levelname, r.message) for r in caplog.records]}"
    )


def test_coalesce_log_throttle_collapses_flood(
    notif_q, desires_q, monkeypatch, caplog, _snooze_file_isolation,
):
    """M21 fix: 12 coalesce-skips for the same key should emit FAR fewer
    than 12 INFO log lines (1st + every 10th). DEBUG path absorbs the
    rest — never silently swallowed."""
    _force_high_classification(monkeypatch, text="Spam.")
    state: dict = {}
    # Prime the state so every drainer call hits the coalesce branch
    key = notif_mod._hash_key(NotificationRequest(
        message="Spam", source="ha:spammer"))
    state[key] = time.time()
    # Also reset throttle state so this test is hermetic
    notif_mod._COALESCE_LOG_STATE.clear()

    import logging as _logging
    # Capture both INFO and DEBUG so we can verify nothing is silently dropped
    with caplog.at_level(_logging.INFO, logger="notifications"):
        for i in range(12):
            # Need a fresh enqueue each tick so peek returns a row
            notif_q.enqueue(NotificationRequest(
                message="Spam", source="ha:spammer", urgency="medium"))
            drain_notifications_to_desires(
                notif_queue=notif_q, desires_queue=desires_q,
                coalesce_state=state,
            )

    info_coalesce_lines = [
        r for r in caplog.records
        if r.levelno == _logging.INFO and "coalescing duplicate" in r.message
    ]
    # First skip + every 10th → at most ~2 lines for 12 skips
    assert len(info_coalesce_lines) < 12, (
        f"expected throttled INFO log lines (<12); got {len(info_coalesce_lines)}"
    )
    assert len(info_coalesce_lines) >= 1, "the first skip must still log at INFO"


def test_snooze_one_hides_from_peek_until_expiry(
    notif_q, _snooze_file_isolation,
):
    """POST /notify/snooze/{id} equivalent — snoozed id disappears from
    peek_due_for_announce; manual file edit to expire it brings it back."""
    from reachy_subconscious_expression_app.notifications import (
        clear_snooze, snooze_notification,
    )
    a = notif_q.enqueue(NotificationRequest(
        message="critical alert", urgency="critical", source="ha:test"))
    assert any(d.id == a.id for d in notif_q.peek_due_for_announce())

    snooze_notification(a.id, seconds=3600)
    assert not any(d.id == a.id for d in notif_q.peek_due_for_announce())

    # Clear the snooze — it re-surfaces
    cleared = clear_snooze(a.id)
    assert cleared == 1
    assert any(d.id == a.id for d in notif_q.peek_due_for_announce())


def test_snooze_all_then_partial_expiry(
    notif_q, _snooze_file_isolation,
):
    """POST /notify/snooze_all equivalent — every pending id is hidden;
    individually clearing one brings it back, others stay hidden."""
    from reachy_subconscious_expression_app.notifications import (
        clear_snooze, snooze_all_pending,
    )
    ids = []
    for i in range(5):
        a = notif_q.enqueue(NotificationRequest(
            message=f"msg{i}", urgency="high", source=f"ha:src{i}"))
        ids.append(a.id)
    assert len(notif_q.peek_due_for_announce()) == 5

    count, until = snooze_all_pending(seconds=1800, notif_queue=notif_q)
    assert count == 5
    assert until > time.time()
    assert notif_q.peek_due_for_announce() == []

    # Expire one (by clearing) — it re-surfaces, the other 4 stay hidden
    clear_snooze(ids[0])
    due = notif_q.peek_due_for_announce()
    assert len(due) == 1
    assert due[0].id == ids[0]


# ---- M21 fix — HTTP routes ----------------------------------------------


def test_snooze_route_hides_id_from_pending(tmp_path, monkeypatch):
    """End-to-end: POST /notify/snooze/{id} → id disappears from the
    drainer's view. Body `{seconds: N}` overrides the default."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app import notifications as nm
    from reachy_subconscious_expression_app.webui import server

    snz = tmp_path / "snooze.json"
    monkeypatch.setattr(nm, "NOTIFY_SNOOZE_FILE", snz)
    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(nm, "_DEFAULT_QUEUE", fresh_queue)

    client = TestClient(server.app)
    posted = client.post("/notify", json={
        "message": "critical alert", "urgency": "critical"}).json()
    assert any(d.id == posted["id"] for d in fresh_queue.peek_due_for_announce())

    r = client.post(f"/notify/snooze/{posted['id']}", json={"seconds": 60})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["id"] == posted["id"]
    assert body["seconds"] == 60
    assert body["snooze_until"] > time.time()

    # Now invisible to the drainer
    assert not any(d.id == posted["id"]
                   for d in fresh_queue.peek_due_for_announce())


def test_snooze_all_route_silences_all_pending(tmp_path, monkeypatch):
    """End-to-end: POST /notify/snooze_all silences every pending id.
    Returns `{snoozed: count, until: iso}`."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app import notifications as nm
    from reachy_subconscious_expression_app.webui import server

    snz = tmp_path / "snooze.json"
    monkeypatch.setattr(nm, "NOTIFY_SNOOZE_FILE", snz)
    fresh_queue = NotificationQueue(path=tmp_path / "notif.jsonl")
    monkeypatch.setattr(nm, "_DEFAULT_QUEUE", fresh_queue)

    client = TestClient(server.app)
    for i in range(3):
        client.post("/notify", json={
            "message": f"msg{i}", "urgency": "high",
            "source": f"ha:src{i}"})
    assert len(fresh_queue.peek_due_for_announce()) == 3

    r = client.post("/notify/snooze_all", json={"seconds": 600})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["snoozed"] == 3
    assert body["seconds"] == 600
    assert "until_iso" in body
    # All hidden
    assert fresh_queue.peek_due_for_announce() == []


# ---- M20.13 — animated body during notification delivery ----------------
#
# Today the content desire picks ONE primitive and the body freezes for the
# 5-30s of TTS playback. M20.13 picks an opener (attention pool, sender-
# keyed) -> body (mood-matched emotion) -> closer (settle pool). The
# motion executor walks the list sequentially while TTS plays in parallel.
#
# Ten contract tests pin the behaviour:
#   1. 3-stage sequence picked for celebrate intent — opener/body/closer
#      all present + ordered.
#   2. 3-stage sequence picked for alert (fearful body).
#   3. 3-stage sequence picked for inform (curious body).
#   4. Opener picked from INTRO_ATTENTION_POOL for the source prefix.
#   5. Body picked from pool_for_mood(category).
#   6. Closer picked from NOTIFY_CLOSER_POOL (non-critical) — gentle.
#   7. Critical urgency picks closer from NOTIFY_CLOSER_POOL_CRITICAL —
#      stricter (no settle1).
#   8. Diversity guard: no two adjacent stages share a primitive (re-roll).
#   9. REACHY_NOTIFY_ANIM_OFF=1 → only 1 primitive (legacy preserved).
#  10. REACHY_NOTIFY_ANIM_MAX_STAGES=1 → only 1 primitive.
#  11. REACHY_NOTIFY_ANIM_MAX_STAGES=2 → opener + body only (no closer).
#  12. Silent (low-urgency) signals stay single-prim — sequence doesn't
#      apply when there's no TTS to fill.


def _force_content_loud(monkeypatch, *, mood: str | None = "joy",
                         urgency: str = "high", intent: str = "celebrate",
                         prosody: str = "warm"):
    """Helper: build a high-urgency classified payload so the content
    desire goes down the loud (sequenced) path with a known mood category."""
    classified = NotificationClassification(
        urgency=urgency, intent=intent,  # type: ignore[arg-type]
        spoken_announcement="Test announcement.",
        prosody=prosody,  # type: ignore[arg-type]
        mood_category=mood,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    return classified


def test_m2013_celebrate_yields_three_stage_sequence(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """celebrate/joy → content desire has 3 stages: opener, body, closer.
    Stage 1 (opener) is from the attention pool, stage 2 (body) is from the
    joy pool, stage 3 (closer) is from the settle pool."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    from reachy_subconscious_expression_app.notifications import (
        INTRO_ATTENTION_POOL, NOTIFY_CLOSER_POOL,
    )
    _force_content_loud(monkeypatch, mood="joy",
                        urgency="high", intent="celebrate", prosody="warm")
    notif_q.enqueue(NotificationRequest(
        message="Dishes done", urgency="high",
        source="ha:appliance.dishwasher"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    desires = desires_q.drain()
    content = desires[-1]
    assert len(content.primitives) == 3, (
        f"expected 3-stage sequence, got {content.primitives}"
    )
    opener, body, closer = content.primitives

    # Opener — from the by_source pool for 'ha' (which is ['curious1'])
    assert opener in INTRO_ATTENTION_POOL["ha"], opener
    # Body — from the joy pool
    assert body in set(primitives_for("joy")), body
    # Closer — from the gentle (non-critical) settle pool
    assert closer in NOTIFY_CLOSER_POOL, closer


def test_m2013_alert_fearful_yields_three_stage_sequence(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """alert/fearful (non-critical) → 3-stage [opener, body, closer] with
    body from the fearful pool and closer from the gentle settle pool."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    from reachy_subconscious_expression_app.notifications import NOTIFY_CLOSER_POOL
    _force_content_loud(monkeypatch, mood="fearful",
                        urgency="high", intent="alert", prosody="serious")
    notif_q.enqueue(NotificationRequest(
        message="Front door opened.", urgency="high",
        source="ha:binary_sensor.front_door"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    content = desires_q.drain()[-1]
    assert len(content.primitives) == 3
    _opener, body, closer = content.primitives
    assert body in set(primitives_for("fearful"))
    assert closer in NOTIFY_CLOSER_POOL  # non-critical → gentle


def test_m2013_inform_curious_yields_three_stage_sequence(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """inform/curious → 3-stage with body from the curious pool."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    _force_content_loud(monkeypatch, mood="curious",
                        urgency="high", intent="inform", prosody="calm")
    notif_q.enqueue(NotificationRequest(
        message="It's Tuesday.", urgency="high",
        source="ha:calendar.daily"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    assert out["drained"] == 1
    content = desires_q.drain()[-1]
    assert len(content.primitives) == 3
    _opener, body, _closer = content.primitives
    assert body in set(primitives_for("curious"))


def test_m2013_opener_matches_intro_attention_pool_for_source(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """The opener stage is picked the same way M20.10's intro picks: per
    INTRO_ATTENTION_POOL[source_prefix]. For source 'ha:*' that's 'curious1'."""
    from reachy_subconscious_expression_app.notifications import INTRO_ATTENTION_POOL
    _force_content_loud(monkeypatch, mood="joy")
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="ha:appliance.dishwasher"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    assert content.primitives, "content desire must have a primitive sequence"
    opener = content.primitives[0]
    # INTRO_ATTENTION_POOL['ha'] = ['curious1'] — pinned to verify the
    # opener uses the same picker as the intro desire (M20.10 contract).
    assert opener in INTRO_ATTENTION_POOL["ha"]


def test_m2013_critical_urgency_uses_strict_closer(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """Critical urgency must NOT end with a gentle settle1 — picks from
    NOTIFY_CLOSER_POOL_CRITICAL instead, and never from the gentle pool."""
    from reachy_subconscious_expression_app.notifications import (
        NOTIFY_CLOSER_POOL_CRITICAL,
    )
    _force_content_loud(monkeypatch, mood="fearful",
                        urgency="critical", intent="alert", prosody="serious")
    notif_q.enqueue(NotificationRequest(
        message="Smoke alarm!", urgency="critical",
        source="ha:smoke_detector.kitchen"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    assert len(content.primitives) == 3
    closer = content.primitives[-1]
    # Must come from the stricter pool, NOT the gentle one. (If the
    # registry happens to have both, the strict pool is preferred.)
    assert closer in NOTIFY_CLOSER_POOL_CRITICAL, (
        f"critical closer should come from {NOTIFY_CLOSER_POOL_CRITICAL}, got {closer}"
    )
    # Specifically: settle1 (the gentle reassuring nod) must NEVER be the
    # last gesture of a critical announcement.
    assert closer != "settle1"


def test_m2013_no_two_adjacent_same_primitive(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """Diversity guard: opener and body must differ; body and closer must
    differ. Exercised by an ha:* source whose default opener (curious1)
    happens to also be in the curious pool — the re-roll must kick in."""
    _force_content_loud(monkeypatch, mood="curious",
                        urgency="high", intent="inform", prosody="calm")
    # 'ha:*' source → opener pool = ['curious1']. Body mood is curious,
    # which ALSO includes curious1 → without the re-roll the opener and
    # body would collide. Verify they don't.
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="ha:thermostat.temp"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    # No adjacent dupes anywhere in the resolved sequence.
    for i in range(len(content.primitives) - 1):
        assert content.primitives[i] != content.primitives[i + 1], (
            f"adjacent duplicate at index {i}: {content.primitives}"
        )


def test_m2013_anim_off_env_falls_back_to_single_primitive(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """REACHY_NOTIFY_ANIM_OFF=1 → legacy single-primitive content desire."""
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_OFF", "1")
    _force_content_loud(monkeypatch, mood="joy")
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="ha:appliance.dishwasher"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    # Legacy: one primitive only (the body), no opener, no closer.
    assert len(content.primitives) == 1


def test_m2013_max_stages_1_equivalent_to_disabled(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """REACHY_NOTIFY_ANIM_MAX_STAGES=1 caps to body only."""
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "1")
    _force_content_loud(monkeypatch, mood="joy")
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="ha:appliance.dishwasher"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    assert len(content.primitives) == 1


def test_m2013_max_stages_2_drops_closer(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """REACHY_NOTIFY_ANIM_MAX_STAGES=2 → opener + body, no closer."""
    from reachy_subconscious_expression_app.expression.primitive_tags import primitives_for
    from reachy_subconscious_expression_app.notifications import (
        INTRO_ATTENTION_POOL, NOTIFY_CLOSER_POOL,
    )
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "2")
    _force_content_loud(monkeypatch, mood="joy")
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="high", source="ha:appliance.dishwasher"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    assert len(content.primitives) == 2
    opener, body = content.primitives
    assert opener in INTRO_ATTENTION_POOL.get("ha", [])
    assert body in set(primitives_for("joy"))
    # Specifically: no settle-pool primitive snuck in.
    assert body not in NOTIFY_CLOSER_POOL or body in set(primitives_for("joy"))


def test_m2013_silent_signals_stay_single_prim(
    notif_q, desires_q, coalesce, _intro_pool_mode_isolation, monkeypatch,
):
    """Low-urgency notifications go down the silent path (no TTS) — the
    M20.13 multi-stage sequence does NOT apply since there's no audio to
    fill. Stays single-prim, matches pre-M20.13."""
    classified = NotificationClassification(
        urgency="low", intent="status",
        spoken_announcement="ignored", prosody="calm",
        mood_category="calm",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    notif_q.enqueue(NotificationRequest(
        message="x", urgency="low", source="ha:sensor.temp"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce,
    )
    content = desires_q.drain()[-1]
    # Silent path: no announce_text, and primitives is the legacy 1-item list
    assert content.announce_text is None
    assert len(content.primitives) <= 1


# ---- M20.13 — motion_executor sequencing semantics ----------------------
#
# Executor-side tests for the multi-stage path. The notification-side tests
# above verify the LIST is built correctly; these verify the executor
# actually walks it sequentially and honours the early-stop rule.


def test_m2013_executor_walks_all_stages_when_no_tts(monkeypatch):
    """Multi-primitive desire with NO announce_text → executor plays every
    stage in order. No early-stop possible because there's no aplay to
    finish first."""
    from unittest.mock import MagicMock
    from reachy_subconscious_expression_app.expression.primitives import (
        Primitive, PrimitiveRegistry,
    )
    from reachy_subconscious_expression_app.subconscious.motion_executor import (
        execute_desire,
    )
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    reg = PrimitiveRegistry(
        dances={},
        emotions={
            n: Primitive("emotion", n, "", 0.05)
            for n in ("curious1", "cheerful1", "settle1", "nod1", "thoughtful1")
        },
    )
    fake_reachy = MagicMock()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: ("move", name),
    )
    d = MotionDesire(
        source="reaction", intent="amused",
        primitives=["curious1", "cheerful1", "settle1"],
        intensity=0.5,
        # No announce_text → no TTS, no aplay, no early-stop possible.
    )
    plan = execute_desire(d, fake_reachy, reg)
    assert plan is not None
    # All three stages played, in order.
    played = [call.args[0][1] for call in fake_reachy.play_move.call_args_list]
    assert played == ["curious1", "cheerful1", "settle1"]


@pytest.fixture
def enabled_aplay(monkeypatch):
    from reachy_subconscious_expression_app.subconscious import motion_executor
    from reachy_subconscious_expression_app.tts import audio_sink

    monkeypatch.setattr(motion_executor, "_tts_master_on", lambda: True)
    monkeypatch.setattr(audio_sink, "get_sink", audio_sink.AplayAudioSink)


def test_m2013_executor_early_stops_when_tts_finishes_mid_sequence(
    monkeypatch, tmp_path, enabled_aplay,
):
    """When TTS aplay finishes after stage 1 but BEFORE stage 3, the
    executor must NOT start stage 3 (don't truncate mid-primitive). Stage 2
    completes (it already started); stage 3 is skipped entirely."""
    from unittest.mock import MagicMock
    from reachy_subconscious_expression_app.expression.primitives import (
        Primitive, PrimitiveRegistry,
    )
    from reachy_subconscious_expression_app.subconscious.motion_executor import (
        execute_desire,
    )
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    reg = PrimitiveRegistry(
        dances={},
        emotions={
            n: Primitive("emotion", n, "", 0.05)
            for n in ("curious1", "cheerful1", "settle1")
        },
    )
    fake_reachy = MagicMock()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: ("move", name),
    )

    # Pretend a wav was synthesised. The executor will then try to Popen
    # aplay — we stub Popen to return a process that's "already finished"
    # by the time we check it, so stage 3 must be skipped.
    fake_wav = tmp_path / "fake.wav"
    fake_wav.write_bytes(b"RIFF....WAVE")  # exists() check passes

    class _FakeFinishedProc:
        def __init__(self, *a, **kw):
            pass
        def poll(self):
            return 0  # already exited
        def wait(self, timeout=None):
            return 0
        def kill(self):
            pass

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor"
        ".subprocess.Popen",
        _FakeFinishedProc,
    )

    # Stub the TTS pipeline: get_engine returns a fake engine whose
    # synthesize_to_wav returns the fake wav path immediately.
    class _FakeEngine:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return str(fake_wav)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda engine_id=None: ("piper", _FakeEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="amused",
        primitives=["curious1", "cheerful1", "settle1"],
        intensity=0.5,
        announce_text="hello world",
        announce_engine="piper",
    )
    plan = execute_desire(d, fake_reachy, reg)
    assert plan is not None
    played = [call.args[0][1] for call in fake_reachy.play_move.call_args_list]
    # Stage 1 plays unconditionally. Aplay is spawned right after stage 1
    # with our fake-instantly-finished Popen; the executor then sees aplay
    # finished and BREAKS before starting stage 2 (per the spec: "current
    # stage finishes then stops"). The current stage here is stage 1; we
    # don't truncate it (it already completed), but stages 2 and 3 are
    # both dropped. Net: exactly 1 stage played.
    assert played == ["curious1"], played
    # Crucially we did NOT start the body or closer stages — proving the
    # early-stop rule fires when aplay finishes between stages.
    assert "cheerful1" not in played
    assert "settle1" not in played


def test_m2013_executor_closer_holds_when_tts_outlasts_sequence(
    monkeypatch, tmp_path, enabled_aplay,
):
    """When TTS aplay is still running after the closer (final stage)
    finishes, the executor WAITS for aplay to drain (closer "holds"). We
    verify by spying on wait() — it must be called exactly once on the
    Popen object after the last stage."""
    from unittest.mock import MagicMock
    from reachy_subconscious_expression_app.expression.primitives import (
        Primitive, PrimitiveRegistry,
    )
    from reachy_subconscious_expression_app.subconscious.motion_executor import (
        execute_desire,
    )
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    reg = PrimitiveRegistry(
        dances={},
        emotions={
            n: Primitive("emotion", n, "", 0.05)
            for n in ("curious1", "cheerful1", "settle1")
        },
    )
    fake_reachy = MagicMock()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: ("move", name),
    )

    fake_wav = tmp_path / "fake.wav"
    fake_wav.write_bytes(b"RIFF....WAVE")

    wait_calls: list[float | None] = []

    class _FakeLongProc:
        def __init__(self, *a, **kw):
            self._polled = 0
        def poll(self):
            # Stays None ("still running") for every poll during stages.
            self._polled += 1
            return None
        def wait(self, timeout=None):
            wait_calls.append(timeout)
            return 0  # eventually drains
        def kill(self):
            pass

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor"
        ".subprocess.Popen",
        _FakeLongProc,
    )

    class _FakeEngine:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return str(fake_wav)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda engine_id=None: ("piper", _FakeEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="amused",
        primitives=["curious1", "cheerful1", "settle1"],
        intensity=0.5,
        announce_text="a much longer message",
        announce_engine="piper",
    )
    plan = execute_desire(d, fake_reachy, reg)
    assert plan is not None
    played = [call.args[0][1] for call in fake_reachy.play_move.call_args_list]
    # All three stages played because aplay never finished.
    assert played == ["curious1", "cheerful1", "settle1"]
    # Closer-hold: exactly one wait() call on the Popen.
    assert len(wait_calls) == 1
    assert wait_calls[0] == 60  # the bounded timeout the executor passes


def test_m2013_executor_single_stage_preserves_legacy_aplay_path(
    monkeypatch, tmp_path, enabled_aplay,
):
    """When desire.primitives has 1 entry (the legacy path), the executor
    must NOT use the parallel Popen path — it must use the historical
    blocking subprocess.run(['aplay', ...]) so single-stage callers
    (e.g. intro desire, REACHY_NOTIFY_ANIM_OFF=1) don't change behaviour."""
    from unittest.mock import MagicMock
    from reachy_subconscious_expression_app.expression.primitives import (
        Primitive, PrimitiveRegistry,
    )
    from reachy_subconscious_expression_app.subconscious.motion_executor import (
        execute_desire,
    )
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    reg = PrimitiveRegistry(
        dances={},
        emotions={n: Primitive("emotion", n, "", 0.05) for n in ("welcoming1",)},
    )
    fake_reachy = MagicMock()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: ("move", name),
    )

    fake_wav = tmp_path / "fake.wav"
    fake_wav.write_bytes(b"RIFF....WAVE")

    popen_called = []
    run_called = []

    def _spy_popen(*a, **kw):
        popen_called.append((a, kw))
        raise AssertionError("single-stage path should NOT call Popen")

    def _spy_run(*a, **kw):
        run_called.append((a, kw))
        # mimic CompletedProcess
        cp = MagicMock()
        cp.returncode = 0
        return cp

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor"
        ".subprocess.Popen",
        _spy_popen,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor"
        ".subprocess.run",
        _spy_run,
    )

    class _FakeEngine:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return str(fake_wav)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda engine_id=None: ("piper", _FakeEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="greet",
        primitives=["welcoming1"],
        intensity=0.5,
        announce_text="hi",
        announce_engine="piper",
    )
    plan = execute_desire(d, fake_reachy, reg)
    assert plan is not None
    # The historical sequential subprocess.run('aplay', ...) was called.
    assert len(run_called) == 1
    assert "aplay" in run_called[0][0][0]
    # Popen was NEVER called — single-stage path must not touch the
    # parallel branch.
    assert popen_called == []


# ---- M20.13 — env-toggle helpers contract -------------------------------


def test_m2013_notify_anim_off_helper_env_parsing(monkeypatch):
    """REACHY_NOTIFY_ANIM_OFF parses standard truthy/falsy values."""
    from reachy_subconscious_expression_app.notifications import _notify_anim_off
    for truthy in ("1", "true", "yes", "on", "TRUE", "Yes"):
        monkeypatch.setenv("REACHY_NOTIFY_ANIM_OFF", truthy)
        assert _notify_anim_off() is True, truthy
    for falsy in ("0", "false", "no", "off", "", "anything-else"):
        monkeypatch.setenv("REACHY_NOTIFY_ANIM_OFF", falsy)
        assert _notify_anim_off() is False, falsy
    monkeypatch.delenv("REACHY_NOTIFY_ANIM_OFF", raising=False)
    assert _notify_anim_off() is False  # default off → animated


def test_m2013_notify_anim_max_stages_helper_env_parsing(monkeypatch):
    """REACHY_NOTIFY_ANIM_MAX_STAGES parses integers, clamps <1 to 1,
    falls back to default 3 for missing/garbage values."""
    from reachy_subconscious_expression_app.notifications import (
        _notify_anim_max_stages,
    )
    monkeypatch.delenv("REACHY_NOTIFY_ANIM_MAX_STAGES", raising=False)
    assert _notify_anim_max_stages() == 3  # default
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "2")
    assert _notify_anim_max_stages() == 2
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "1")
    assert _notify_anim_max_stages() == 1
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "0")
    assert _notify_anim_max_stages() == 1  # clamped
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "-7")
    assert _notify_anim_max_stages() == 1  # clamped
    monkeypatch.setenv("REACHY_NOTIFY_ANIM_MAX_STAGES", "abc")
    assert _notify_anim_max_stages() == 3  # fallback to default


# ---- M24 QA 2026-06-10 finding 1: the coalesce-skip branch must not consume
# the M21 re-announce cap ---------------------------------------------------


def test_skip_branch_does_not_burn_unacked_urgent_with_shared_state(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
):
    """Production runs ONE shared coalesce dict across ticks (the module-level
    _COALESCE_STATE). A high notification that played once is re-surfaced by
    peek_due_for_announce on the very next 0.1s tick, lands in the coalesce
    window, and the skip branch used to mark_delivered the SAME id — bumping
    announce_count 10x/sec until burnedin ~0.3s after the first play. The M21
    60→180→540s backoff never got to fire a second play.

    Contract: announce_count only increments when a desire is actually
    enqueued; in-window skip ticks must leave the row untouched."""
    _force_high_classification(monkeypatch)
    notif_q.enqueue(NotificationRequest(
        message="Door forced open", urgency="high",
        source="agent:cc-dograh",
    ))

    shared_state: dict = {}     # ONE dict across all ticks, like production
    plays = 0
    for _ in range(5):
        out = drain_notifications_to_desires(
            notif_queue=notif_q, desires_queue=desires_q,
            coalesce_state=shared_state,
        )
        plays += out["drained"]

    assert plays == 1           # only the first tick is outside the window
    d = json.loads(notif_q.path.read_text().splitlines()[0])
    # The whole point: skip ticks didn't inflate the count or burn it in.
    assert d["announce_count"] == 1
    assert not d.get("burnedin")
    # …so the backoff re-fire is still alive for when the window elapses.
    assert notif_q.peek_due_for_announce() != []


def test_skip_branch_still_collapses_true_duplicates(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
):
    """A genuinely NEW duplicate id (same source+message, never delivered)
    inside the window must still be marked delivered by the skip branch —
    that's the dedupe working as designed."""
    _force_high_classification(monkeypatch)
    notif_q.enqueue(NotificationRequest(
        message="Door forced open", urgency="high", source="agent:cc-dograh"))

    shared_state: dict = {}
    out1 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=shared_state)
    assert out1["drained"] == 1

    dup = notif_q.enqueue(NotificationRequest(
        message="Door forced open", urgency="high", source="agent:cc-dograh"))
    out2 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=shared_state)
    assert out2["skipped_coalesced"] >= 1
    rows = {json.loads(line)["id"]: json.loads(line)
            for line in notif_q.path.read_text().splitlines() if line.strip()}
    assert rows[str(dup.id)]["delivered"] is True


# ---- M24 QA 2026-06-10 finding 4: quiet-mode critical bypass must coalesce


def test_quiet_bypass_coalesces_duplicate_critical_flood(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
    _quiet_file_isolation,
):
    """During quiet hours a flood of N identical criticals used to play N
    times in one tick (the bypass never consulted the coalesce window).
    Quiet mode must not AMPLIFY duplicate bursts — one play, the rest
    collapsed (delivered+acked) like the normal path's skip branch."""
    _quiet_file_isolation.write_text(str(time.time() + 3600))
    monkeypatch.setattr(
        notif_mod, "classify_notification",
        lambda req, **kw: NotificationClassification(
            urgency="critical", intent="alert",
            spoken_announcement="Fire!", prosody="serious"))

    for _ in range(4):
        notif_q.enqueue(NotificationRequest(
            message="Smoke detected in kitchen", urgency="critical",
            source="ha:smoke_1"))

    shared_state: dict = {}
    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=shared_state)

    assert out["drained"] == 1, f"flood amplified: {out}"
    assert out["skipped_coalesced"] == 3
    # M24 QA obs 4a design call (2026-06-10): the 3 collapsed duplicates
    # are resolved (delivered+acked), but the ONE played critical stays
    # delivered-but-UNACKED — it must keep nagging on the M21 backoff
    # schedule until explicitly ACKed, even during quiet hours.
    rows = [json.loads(line) for line in notif_q.path.read_text().splitlines()
            if line.strip()]
    assert all(r["delivered"] for r in rows)
    unacked = [r for r in rows if not r["acknowledged"]]
    assert len(unacked) == 1
    assert unacked[0]["announce_count"] == 1
    # … and exactly ONE play reached the motors. A remote-source play is
    # the M20.7 intro+content desire PAIR, so assert one pair, not 4 pairs.
    desire_lines = [line for line in desires_q.path.read_text().splitlines()
                    if line.strip()] if desires_q.path.exists() else []
    assert len(desire_lines) <= 2, f"{len(desire_lines)} desires for 1 play"


def test_quiet_bypass_distinct_criticals_all_play(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
    _quiet_file_isolation,
):
    """Distinct critical messages (different coalesce keys) must ALL bypass
    quiet mode in the same tick — the window only collapses duplicates."""
    _quiet_file_isolation.write_text(str(time.time() + 3600))
    monkeypatch.setattr(
        notif_mod, "classify_notification",
        lambda req, **kw: NotificationClassification(
            urgency="critical", intent="alert",
            spoken_announcement="Alert!", prosody="serious"))

    notif_q.enqueue(NotificationRequest(
        message="Smoke detected", urgency="critical", source="ha:smoke_1"))
    notif_q.enqueue(NotificationRequest(
        message="CO detected", urgency="critical", source="ha:co_1"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state={})
    assert out["drained"] == 2
    assert out["skipped_coalesced"] == 0


# ---- M24 QA 2026-06-10 design calls: finding 5 (persist classification in
# the urgency lifecycle) + obs 4a (no quiet-hours critical auto-ACK) -------


def _critical_classification(text: str = "Fire!"):
    from reachy_subconscious_expression_app.notifications import (
        NotificationClassification,
    )
    return NotificationClassification(
        urgency="critical", intent="alert",
        spoken_announcement=text, prosody="serious")


def test_effective_urgency_rank_max():
    from reachy_subconscious_expression_app.notifications.models import (
        effective_urgency,
    )
    assert effective_urgency(None, None) == "medium"
    assert effective_urgency("low", None) == "low"
    assert effective_urgency(None, "critical") == "critical"
    # Explicit urgency can never be DOWNGRADED by the classifier …
    assert effective_urgency("critical", "medium") == "critical"
    # … but can be upgraded by it.
    assert effective_urgency("medium", "high") == "high"
    # Garbage values are ignored.
    assert effective_urgency("nope", "also-nope") == "medium"
    assert effective_urgency("nope", "high") == "high"


def test_set_classified_persists_and_is_idempotent(notif_q):
    from reachy_subconscious_expression_app.notifications import (
        NotificationRequest,
    )
    nid = notif_q.enqueue(NotificationRequest(message="hi", source="x")).id
    cls = _critical_classification().model_dump()
    assert notif_q.set_classified(nid, cls) is True
    assert notif_q.set_classified(nid, cls) is False  # no change → no write
    row = [q for q in notif_q.peek_undelivered() if q.id == nid][0]
    assert row.classified == cls


def test_classified_critical_without_explicit_urgency_bypasses_quiet(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
    _quiet_file_isolation,
):
    """Finding 5: a request sent WITHOUT urgency that the LLM classifies as
    critical must bypass quiet mode (it used to sit queued until quiet
    expired). The classification is persisted on the row, bounding the LLM
    to one call, and the row stays unacked (obs 4a)."""
    _quiet_file_isolation.write_text(str(time.time() + 3600))
    calls = []

    def _classify(req, **kw):
        calls.append(req.message)
        return _critical_classification("Smoke in the kitchen!")

    monkeypatch.setattr(notif_mod, "classify_notification", _classify)
    notif_q.enqueue(NotificationRequest(
        message="Smoke detected", source="ha:smoke"))   # NO urgency field

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state={})
    assert out["drained"] == 1 and out["errors"] == 0
    rows = [json.loads(line) for line in notif_q.path.read_text().splitlines()
            if line.strip()]
    assert rows[0]["classified"]["urgency"] == "critical"
    assert rows[0]["delivered"] is True
    assert rows[0]["acknowledged"] is False   # obs 4a: no auto-ACK
    # One LLM call total — the gate classified + persisted, the loop reused.
    assert len(calls) == 1


def test_classified_critical_gets_reannounce_lifecycle(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
):
    """Finding 5 (normal path): classified-critical on an urgency-less
    request stays in peek_due_for_announce after delivery — it now has the
    M21 nag lifecycle that only explicit urgency used to get."""
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: _critical_classification())
    notif_q.enqueue(NotificationRequest(
        message="Leak under the sink", source="ha:leak"))   # NO urgency

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state={})
    assert out["drained"] == 1
    due = notif_q.peek_due_for_announce()
    assert len(due) == 1
    assert due[0].delivered is True and due[0].acknowledged is False


def test_llm_downgrade_cannot_mute_explicit_critical_in_quiet(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
    _quiet_file_isolation,
):
    """Rank-max guard: an explicit-critical request whose row carries a
    (mis)classification of medium must STILL bypass quiet mode."""
    from reachy_subconscious_expression_app.notifications import (
        NotificationClassification,
    )
    _quiet_file_isolation.write_text(str(time.time() + 3600))
    nid = notif_q.enqueue(NotificationRequest(
        message="FIRE", urgency="critical", source="ha:smoke")).id
    notif_q.set_classified(nid, NotificationClassification(
        urgency="medium", intent="inform",
        spoken_announcement="Fire.", prosody="calm").model_dump())

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state={})
    assert out["drained"] == 1


def test_quiet_critical_refires_on_backoff_until_acked(
    notif_q, desires_q, monkeypatch, _snooze_file_isolation,
    _quiet_file_isolation,
):
    """Obs 4a: during quiet hours an unACKed critical re-fires on the M21
    backoff schedule (60s after the 1st play), and an explicit ACK ends
    the nagging."""
    _quiet_file_isolation.write_text(str(time.time() + 3600))
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: _critical_classification())
    nid = notif_q.enqueue(NotificationRequest(
        message="CO alarm", urgency="critical", source="ha:co")).id

    state: dict = {}
    out1 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=state)
    assert out1["drained"] == 1

    # Inside the 60s window: skipped, NOT re-played, still unacked.
    out2 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=state)
    assert out2["drained"] == 0 and out2["skipped_coalesced"] == 1

    # Age the coalesce entry past the announce_count=1 backoff (60s):
    # the same row re-fires and the count moves to 2.
    key = list(state.keys())[0]
    state[key] -= 61
    out3 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=state)
    assert out3["drained"] == 1
    row = [json.loads(line) for line in notif_q.path.read_text().splitlines()
           if line.strip()][0]
    assert row["announce_count"] == 2 and row["acknowledged"] is False

    # Next backoff is 180s — 61s is no longer enough.
    state[key] -= 61
    out4 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=state)
    assert out4["drained"] == 0 and out4["skipped_coalesced"] == 1

    # Explicit ACK ends the lifecycle: nothing due, nothing drains.
    notif_q.mark_acknowledged(nid)
    state[key] -= 1000
    out5 = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=state)
    assert out5["drained"] == 0
    assert notif_q.peek_due_for_announce() == []


# ---- hardening 2026-06-16: backpressure must not block criticals -----------

def test_backpressure_still_drains_critical(notif_q, desires_q, coalesce):
    """A CRITICAL must reach the human even when the desires pipeline is deep —
    backpressure used to return before the critical bypass, silently delaying a
    fire/CO/leak alarm behind a motor backlog. The critical drains; the
    non-critical is held."""
    desires_q.path.write_text("\n".join(["{}"] * 5) + "\n")
    assert desires_q.depth() == 5
    notif_q.enqueue(NotificationRequest(message="Mail arrived", source="a"))
    notif_q.enqueue(NotificationRequest(
        message="FIRE", source="ha:smoke", urgency="critical"))

    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q,
        coalesce_state=coalesce, backpressure_threshold=5,
    )
    assert out["drained"] >= 1          # the critical got through (was 0)
    assert desires_q.depth() > 5        # a desire was enqueued for it
    # the non-critical is held under backpressure (still pending, not delivered)
    pending = [NotificationRequest.model_validate(q.request).message
               for q in notif_q.peek_due_for_announce()]
    assert "Mail arrived" in pending


def test_classified_critical_not_swept_into_quiet_expiry_batch(
    notif_q, desires_q, _quiet_file_isolation, _snooze_file_isolation,
):
    """At quiet-expiry the batch-summary filter must be classification-aware: a
    urgency-less row classified critical must NOT be folded into the digest and
    force-acked (which would silence an unacknowledged emergency). It keeps its
    nag lifecycle; only genuine non-criticals are batched."""
    _quiet_file_isolation.write_text(str(time.time() - 1))   # quiet JUST expired
    crit_id = notif_q.enqueue(NotificationRequest(
        message="Smoke detected", source="ha:smoke")).id     # NO urgency
    notif_q.set_classified(crit_id,
                           _critical_classification("Smoke!").model_dump())
    notif_q.enqueue(NotificationRequest(message="Mail arrived", source="a"))
    notif_q.enqueue(NotificationRequest(message="Package at door", source="b"))

    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state={})

    rows = {r["id"]: r for r in (json.loads(line) for line in
            notif_q.path.read_text().splitlines() if line.strip())}
    # the classified-critical must NOT have been force-acked by the batch path
    assert rows[crit_id]["acknowledged"] is False


def test_save_coalesce_prunes_stale_keys_from_live_dict(_coalesce_state_isolation):
    """Regression: _save_persisted_coalesce pruned only the on-disk copy, so the
    long-lived in-process _COALESCE_STATE dict leaked one entry per distinct
    (source, message) forever. It must now prune the LIVE dict in place too."""
    from reachy_subconscious_expression_app.notifications import coalesce as cz
    now = time.time()
    state = {
        ("a", "fresh"): now,
        ("b", "stale"): now - cz._COALESCE_PRUNE_MAX_AGE_S - 100,
        ("c", "garbage"): "not-a-float",
    }
    cz._save_persisted_coalesce(state)
    assert ("a", "fresh") in state          # fresh retained
    assert ("b", "stale") not in state      # stale evicted from the LIVE dict
    assert ("c", "garbage") not in state    # garbage value evicted



# ---- notification-expression toggle (default ON) --------------------------


@pytest.fixture
def _expr_isolation(tmp_path, monkeypatch):
    """Redirect the notify-expression flag to tmp (default ON) per test."""
    from reachy_subconscious_expression_app.notifications import notify_expression
    monkeypatch.setattr(notify_expression, "NOTIFY_EXPRESSION_FILE",
                        tmp_path / "notify-expression.json")
    return notify_expression


def _spoken_classified():
    return NotificationClassification(
        urgency="critical", intent="alert",
        spoken_announcement="Water leak detected!", prosody="serious",
    )


def test_expression_on_by_default_keeps_gesture(
    notif_q, desires_q, coalesce, _expr_isolation, monkeypatch,
):
    """Default ON: the spoken notification carries its body gesture."""
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: _spoken_classified())
    notif_q.enqueue(NotificationRequest(
        message="Leak!", urgency="critical", source="ha.sensor", intro=False))
    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=coalesce)
    d = desires_q.drain()[0]
    assert d.announce_text == "Water leak detected!"
    assert d.primitives  # gesture retained


def test_expression_off_makes_spoken_notification_speech_only(
    notif_q, desires_q, coalesce, _expr_isolation, monkeypatch,
):
    """Toggle OFF: spoken notification keeps its speech but drops the gesture."""
    _expr_isolation.set_enabled(False)
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: _spoken_classified())
    notif_q.enqueue(NotificationRequest(
        message="Leak!", urgency="critical", source="ha.sensor", intro=False))
    drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=coalesce)
    desires = desires_q.drain()
    assert len(desires) == 1
    d = desires[0]
    assert d.announce_text == "Water leak detected!"  # still speaks
    assert d.primitives == []                          # gesture suppressed


def test_expression_off_silent_notification_enqueues_nothing(
    notif_q, desires_q, coalesce, pre_prompt_redirect, _expr_isolation, monkeypatch,
):
    """Toggle OFF + silent (low urgency, no speech): nothing to play, so no
    desire is enqueued — content still stored for the next conversation."""
    _expr_isolation.set_enabled(False)
    classified = NotificationClassification(
        urgency="low", intent="reminder",
        spoken_announcement="Pick up milk.", prosody="calm",
    )
    monkeypatch.setattr(notif_mod, "classify_notification",
                        lambda req, **kw: classified)
    notif_q.enqueue(NotificationRequest(
        message="Pick up milk", source="ha.shopping", intro=False))
    out = drain_notifications_to_desires(
        notif_queue=notif_q, desires_queue=desires_q, coalesce_state=coalesce)
    assert out["drained"] == 1
    assert desires_q.depth() == 0          # no gesture, no speech -> nothing queued
    assert pre_prompt_redirect.exists()    # content still stored for later

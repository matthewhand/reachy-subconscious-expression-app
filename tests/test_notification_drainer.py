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
    Also stubs `summarise_batch_with_llm` to None so the default-ON M20.9
    toggle (`batch_summary_llm_active()` → True with no override file)
    doesn't hit the real HF router during the test suite — batch tests
    that want LLM behaviour override this stub explicitly. The original
    function is stashed on `notif_mod._real_summarise_batch_with_llm` so
    the direct unit tests for that function can recover it.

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
    assert desires[0].announce_engine == "piper"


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
    assert content.announce_engine == "piper"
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
    assert desires[0].announce_engine == "piper"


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
    assert desires[1].announce_engine == "piper"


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
    assert desires[0].announce_engine == "piper"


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
    assert desires[1].announce_engine == "piper"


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
    # The 2 non-critical are still pending
    remaining = notif_q.peek_due_for_announce()
    assert len(remaining) == 2
    assert {(NotificationRequest.model_validate(q.request).urgency)
            for q in remaining} <= {"low", "medium"}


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
    from reachy_subconscious_expression_app import llm_models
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
    from reachy_subconscious_expression_app import llm_models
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
    from reachy_subconscious_expression_app import llm_models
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

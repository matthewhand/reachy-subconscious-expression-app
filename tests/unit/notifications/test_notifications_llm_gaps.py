"""Contract tests for the uncovered paths in `notifications/llm.py`.

Complements `test_notification_drainer.py` (which pins summarise-batch
success/no-token/exception and the basic toggle roundtrips) without
duplicating it. Pins here:

  * `classify_notification` — the whole body was untested: missing-deps,
    no-HF-token, success passthrough (title-prefixed user message, default
    model id, response_model), the M20.11 mood_category backfill, explicit
    model override, and the exception → None fallback.
  * `summarise_batch_with_llm` guards — missing-deps, empty input,
    invalid `request` dicts skipped (and the LLM never called when ALL
    entries are invalid).
  * Toggle-file edge cases shared by both M20.9 and M20.12 files —
    unreadable file → default ON, unrecognised content → default ON,
    `clear_*` unlink race → False, `clear_interpret_mode` on a missing
    file → False.
  * `interpret_notification_with_llm` — the whole body was untested:
    missing-deps, no-HF-token, success (prompt fields from `classified`,
    whitespace-stripped result), placeholder fallbacks when `classified`
    is None and the request is bare, and the exception → None fallback.

All LLM traffic is mocked via `instructor.from_openai` (same monkeypatch
style as test_notification_drainer.py); the suite runs offline.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.llm import llm_models
from reachy_subconscious_expression_app import notifications as notif_mod
from reachy_subconscious_expression_app.llm.llm_models import (
    EXPRESSION_DEFAULT_MODEL_ID,
)
from reachy_subconscious_expression_app.notifications import (
    NotificationClassification,
    NotificationRequest,
)
from reachy_subconscious_expression_app.notifications.models import (
    InterpretedNotification,
    _mood_for_intent,
)


# ---- helpers --------------------------------------------------------------


@pytest.fixture
def fake_token(monkeypatch):
    """Pretend an HF token is configured (no env / ~/.cache reads)."""
    monkeypatch.setattr(llm_models, "hf_token", lambda: "fake-token")


@pytest.fixture
def no_token(monkeypatch):
    """Pretend no HF token is configured anywhere."""
    monkeypatch.setattr(llm_models, "hf_token", lambda: None)


def _mock_instructor(monkeypatch, *, returns=None, raises=None):
    """Swap `instructor.from_openai` for a MagicMock whose
    `chat.completions.create` returns `returns` (or raises `raises`).
    Returns the fake so tests can inspect call args."""
    import instructor
    fake = MagicMock()
    if raises is not None:
        fake.chat.completions.create.side_effect = raises
    else:
        fake.chat.completions.create.return_value = returns
    monkeypatch.setattr(instructor, "from_openai", lambda *a, **kw: fake)
    return fake


def _break_instructor_import(monkeypatch):
    """Make `import instructor` raise inside the function under test.
    A None entry in sys.modules makes the import statement fail with
    ImportError without touching the installed package."""
    monkeypatch.setitem(sys.modules, "instructor", None)


# ---- classify_notification (lines 52-98) ----------------------------------


def test_classify_returns_none_when_deps_missing(monkeypatch):
    """ImportError on `import instructor` → graceful None, no raise."""
    _break_instructor_import(monkeypatch)
    req = NotificationRequest(message="hello", source="ha:a")
    assert notif_mod.classify_notification(req) is None


def test_classify_returns_none_without_hf_token(no_token, monkeypatch):
    """No HF token → skip classification entirely (LLM never built)."""
    import instructor

    def _explode(*a, **kw):
        raise AssertionError("LLM client built despite missing token")

    monkeypatch.setattr(instructor, "from_openai", _explode)
    req = NotificationRequest(message="hello", source="ha:a")
    assert notif_mod.classify_notification(req) is None


def test_classify_success_prefixes_title_and_uses_default_model(
    fake_token, monkeypatch,
):
    """Happy path: result passes through untouched (mood supplied), the
    user message is `"{title}: {message}"`, the default expression model
    is used, and response_model is NotificationClassification."""
    classified = NotificationClassification(
        urgency="high", intent="alert",
        spoken_announcement="The front door just opened.",
        prosody="serious", mood_category="fearful",
    )
    fake = _mock_instructor(monkeypatch, returns=classified)

    req = NotificationRequest(
        message="binary_sensor.front_door changed to on",
        title="Front door", source="ha:binary_sensor.front_door",
    )
    out = notif_mod.classify_notification(req)

    assert out is classified
    assert out.mood_category == "fearful"          # NOT overwritten
    kwargs = fake.chat.completions.create.call_args.kwargs
    assert kwargs["model"] == EXPRESSION_DEFAULT_MODEL_ID
    assert kwargs["response_model"] is NotificationClassification
    assert kwargs["messages"][1]["content"] == (
        "Front door: binary_sensor.front_door changed to on"
    )


def test_classify_without_title_sends_bare_message(fake_token, monkeypatch):
    """No title → the user message is exactly `req.message`."""
    classified = NotificationClassification(
        urgency="low", intent="status",
        spoken_announcement="All quiet.", mood_category="calm",
    )
    fake = _mock_instructor(monkeypatch, returns=classified)

    notif_mod.classify_notification(
        NotificationRequest(message="heartbeat ok", source="internal:cron"),
    )
    assert (fake.chat.completions.create.call_args
            .kwargs["messages"][1]["content"]) == "heartbeat ok"


def test_classify_backfills_mood_category_from_intent(
    fake_token, monkeypatch,
):
    """M20.11 — model omits mood_category → backfilled via
    `_mood_for_intent(intent)` (celebrate → joy per INTENT_TO_MOOD)."""
    classified = NotificationClassification(
        urgency="medium", intent="celebrate",
        spoken_announcement="The cake is ready!",
        mood_category=None,
    )
    _mock_instructor(monkeypatch, returns=classified)

    out = notif_mod.classify_notification(
        NotificationRequest(message="oven timer done", source="ha:oven"),
    )
    assert out is not None
    assert out.mood_category == _mood_for_intent("celebrate") == "joy"


def test_classify_honours_explicit_model_override(fake_token, monkeypatch):
    """`model=` kwarg wins over EXPRESSION_DEFAULT_MODEL_ID."""
    classified = NotificationClassification(
        urgency="low", intent="inform",
        spoken_announcement="Noted.", mood_category="curious",
    )
    fake = _mock_instructor(monkeypatch, returns=classified)

    notif_mod.classify_notification(
        NotificationRequest(message="x", source="ha:a"),
        model="custom/model-x",
    )
    assert (fake.chat.completions.create.call_args
            .kwargs["model"]) == "custom/model-x"


def test_classify_returns_none_on_llm_exception(fake_token, monkeypatch):
    """Router blow-up → swallow + None (caller falls back to defaults)."""
    _mock_instructor(monkeypatch, raises=RuntimeError("HF router 502"))
    req = NotificationRequest(message="x", source="ha:a")
    assert notif_mod.classify_notification(req) is None


# ---- summarise_batch_with_llm guards (lines 184-186, 194, 201-202, 208) ---


def test_summarise_batch_returns_none_when_deps_missing(monkeypatch):
    """ImportError on `import instructor` → graceful None."""
    _break_instructor_import(monkeypatch)
    item = SimpleNamespace(request={"message": "x", "source": "ha:a"})
    assert notif_mod.summarise_batch_with_llm([item]) is None


def test_summarise_batch_empty_list_returns_none(fake_token, monkeypatch):
    """Token present but nothing queued → None before any LLM work."""
    import instructor

    def _explode(*a, **kw):
        raise AssertionError("LLM client built for an empty batch")

    monkeypatch.setattr(instructor, "from_openai", _explode)
    assert notif_mod.summarise_batch_with_llm([]) is None


def test_summarise_batch_skips_entries_with_invalid_request(
    fake_token, monkeypatch,
):
    """A queued item whose `request` dict fails NotificationRequest
    validation is skipped; the valid one still reaches the LLM."""
    from reachy_subconscious_expression_app.notifications import BatchSummary
    fake = _mock_instructor(
        monkeypatch, returns=BatchSummary(summary="One quiet update."),
    )

    bad = SimpleNamespace(request={})  # missing required `message`
    good = SimpleNamespace(request={
        "message": "Front door opened", "urgency": "low",
        "source": "ha:binary_sensor.front_door",
    })
    out = notif_mod.summarise_batch_with_llm([bad, good])

    assert out == "One quiet update."
    user_msg = (fake.chat.completions.create.call_args
                .kwargs["messages"][1]["content"])
    lines = user_msg.splitlines()
    assert len(lines) == 1                     # bad entry NOT rendered
    assert "Front door opened" in lines[0]
    assert "[low]" in lines[0]


def test_summarise_batch_all_invalid_returns_none_without_llm_call(
    fake_token, monkeypatch,
):
    """Every entry invalid → None, and the LLM client is never built."""
    import instructor

    def _explode(*a, **kw):
        raise AssertionError("LLM client built with no renderable lines")

    monkeypatch.setattr(instructor, "from_openai", _explode)
    bad1 = SimpleNamespace(request={})
    bad2 = SimpleNamespace(request={"message": ""})  # min_length=1
    assert notif_mod.summarise_batch_with_llm([bad1, bad2]) is None


# ---- toggle-file edge cases (137-138, 143, 162-163, 275-276, 281, 296,
#      300-301) -------------------------------------------------------------


class _RacyPath:
    """exists() says yes, unlink() loses the race. Only the two methods
    the clear_* helpers touch."""

    def exists(self) -> bool:
        return True

    def unlink(self) -> None:
        raise FileNotFoundError("raced away")


def test_batch_toggle_unreadable_file_defaults_on(tmp_path, monkeypatch):
    """File exists but read_text raises (here: it's a directory) →
    default ON, no raise."""
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", tmp_path)
    assert notif_mod.batch_summary_llm_active() is True


def test_batch_toggle_unrecognised_content_defaults_on(
    tmp_path, monkeypatch,
):
    """Content that is neither "0" nor "1" → default ON."""
    p = tmp_path / "batch-summary-llm"
    p.write_text("banana\n")
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", p)
    assert notif_mod.batch_summary_llm_active() is True


def test_clear_batch_summary_llm_unlink_race_returns_false(monkeypatch):
    """exists() → True but unlink() hits FileNotFoundError (another
    process cleared it first) → False, no raise."""
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", _RacyPath())
    assert notif_mod.clear_batch_summary_llm() is False


def test_interpret_toggle_unreadable_file_defaults_on(
    tmp_path, monkeypatch,
):
    """File exists but read_text raises (a directory) → default ON."""
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", tmp_path)
    assert notif_mod.interpret_mode_active() is True


def test_interpret_toggle_unrecognised_content_defaults_on(
    tmp_path, monkeypatch,
):
    """Content that is neither "0" nor "1" → default ON."""
    p = tmp_path / "interpret-mode"
    p.write_text("  yes please  ")
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", p)
    assert notif_mod.interpret_mode_active() is True


def test_clear_interpret_mode_missing_file_returns_false(
    tmp_path, monkeypatch,
):
    """No file to clear → False (idempotent), mirroring the M20.9 file."""
    p = tmp_path / "interpret-mode"
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", p)
    assert not p.exists()
    assert notif_mod.clear_interpret_mode() is False


def test_clear_interpret_mode_unlink_race_returns_false(monkeypatch):
    """unlink() loses the delete race → False, no raise."""
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", _RacyPath())
    assert notif_mod.clear_interpret_mode() is False


def test_set_then_clear_interpret_mode_roundtrip(tmp_path, monkeypatch):
    """set(False) writes "0"; clear() removes the file → back to default
    ON. (The drainer file pins set(True); this pins the off+clear leg.)"""
    p = tmp_path / "interpret-mode"
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE", p)

    notif_mod.set_interpret_mode(False)
    assert p.read_text() == "0"
    assert notif_mod.interpret_mode_active() is False

    assert notif_mod.clear_interpret_mode() is True
    assert not p.exists()
    assert notif_mod.interpret_mode_active() is True


# ---- interpret_notification_with_llm (lines 318-371) ----------------------


def test_interpret_returns_none_when_deps_missing(monkeypatch):
    """ImportError on `import instructor` → graceful None."""
    _break_instructor_import(monkeypatch)
    req = NotificationRequest(message="hello", source="ha:a")
    assert notif_mod.interpret_notification_with_llm(req, None) is None


def test_interpret_returns_none_without_hf_token(no_token, monkeypatch):
    """No HF token → skip, LLM client never built."""
    import instructor

    def _explode(*a, **kw):
        raise AssertionError("LLM client built despite missing token")

    monkeypatch.setattr(instructor, "from_openai", _explode)
    req = NotificationRequest(message="hello", source="ha:a")
    assert notif_mod.interpret_notification_with_llm(req, None) is None


def test_interpret_success_uses_classified_fields_and_strips_text(
    fake_token, monkeypatch,
):
    """Happy path: intent + urgency come from `classified` (winning over
    req.urgency), the prompt carries source/title/message, the result is
    whitespace-stripped, and response_model is InterpretedNotification."""
    fake = _mock_instructor(
        monkeypatch,
        returns=InterpretedNotification(text="  The front door is open.  "),
    )
    req = NotificationRequest(
        message="binary_sensor.front_door state=on (battery 87%)",
        title="Front door", urgency="low",
        source="ha:binary_sensor.front_door",
    )
    classified = NotificationClassification(
        urgency="high", intent="alert",
        spoken_announcement="Door alert.", mood_category="fearful",
    )

    out = notif_mod.interpret_notification_with_llm(req, classified)

    assert out == "The front door is open."        # stripped
    kwargs = fake.chat.completions.create.call_args.kwargs
    assert kwargs["response_model"] is InterpretedNotification
    user_msg = kwargs["messages"][1]["content"]
    assert "Source: ha:binary_sensor.front_door\n" in user_msg
    assert "Urgency: high\n" in user_msg            # classified beats req
    assert "Intent: alert\n" in user_msg
    assert "Title: Front door\n" in user_msg
    assert ("Message: binary_sensor.front_door state=on (battery 87%)\n"
            in user_msg)


def test_interpret_placeholders_when_classified_is_none(
    fake_token, monkeypatch,
):
    """classified=None + bare request → intent "unknown", urgency
    "medium", title "(none)", source "(unknown)" placeholders."""
    fake = _mock_instructor(
        monkeypatch, returns=InterpretedNotification(text="Something."),
    )
    req = NotificationRequest(message="raw cli noise")

    out = notif_mod.interpret_notification_with_llm(req, None)

    assert out == "Something."
    user_msg = fake.chat.completions.create.call_args.kwargs[
        "messages"][1]["content"]
    assert "Source: (unknown)\n" in user_msg
    assert "Urgency: medium\n" in user_msg
    assert "Intent: unknown\n" in user_msg
    assert "Title: (none)\n" in user_msg
    assert "Message: raw cli noise\n" in user_msg


def test_interpret_falls_back_to_req_urgency_when_classified_none(
    fake_token, monkeypatch,
):
    """classified=None but the request carries urgency → req.urgency is
    used (the middle leg of the urgency fallback chain)."""
    fake = _mock_instructor(
        monkeypatch, returns=InterpretedNotification(text="Ok."),
    )
    req = NotificationRequest(message="x", urgency="critical")
    notif_mod.interpret_notification_with_llm(req, None)
    assert "Urgency: critical\n" in (
        fake.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    )


def test_interpret_returns_none_on_llm_exception(fake_token, monkeypatch):
    """Router blow-up → swallow + None (caller keeps spoken_announcement)."""
    _mock_instructor(monkeypatch, raises=RuntimeError("HF router 502"))
    req = NotificationRequest(message="x", source="ha:a")
    classified = NotificationClassification(
        urgency="low", intent="inform", spoken_announcement="Hi.",
    )
    assert notif_mod.interpret_notification_with_llm(req, classified) is None

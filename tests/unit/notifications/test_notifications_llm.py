"""Tests for notifications LLM integration and analysis endpoint routing (Issue #19)."""

from __future__ import annotations
import pytest
from unittest.mock import MagicMock

from reachy_subconscious_expression_app.notifications import (
    NotificationClassification,
    NotificationRequest,
    classify_notification,
    summarise_batch_with_llm,
    interpret_notification_with_llm,
)
from reachy_subconscious_expression_app.notifications.models import (
    BatchSummary,
    InterpretedNotification,
    QueuedNotification,
)
from reachy_subconscious_expression_app.llm import llm_models


def test_classify_notification_local_backend(monkeypatch):
    """When CONVERSATION_BACKEND="local", classification uses local analysis client without HF token."""
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.delenv("HF_TOKEN", raising=False)

    fake_client = MagicMock()
    fake_classification = NotificationClassification(
        intent="inform",
        urgency="medium",
        mood_category="calm",
        spoken_announcement="Hello there!",
    )
    fake_client.chat.completions.create.return_value = fake_classification

    captured = {}
    def fake_analysis_client(model=None, timeout_s=20.0):
        captured["model"] = model
        captured["timeout_s"] = timeout_s
        return fake_client, "qwen3.8-27b"

    monkeypatch.setattr(llm_models, "analysis_client", fake_analysis_client)

    req = NotificationRequest(title="Door", message="Front door opened")
    res = classify_notification(req)

    assert res == fake_classification
    assert captured["timeout_s"] == 20.0
    assert fake_client.chat.completions.create.called


def test_summarise_batch_local_backend(monkeypatch):
    """When CONVERSATION_BACKEND="local", batch summary uses local analysis client without HF token."""
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.delenv("HF_TOKEN", raising=False)

    fake_client = MagicMock()
    fake_summary = BatchSummary(summary="Two notifications received while away.")
    fake_client.chat.completions.create.return_value = fake_summary

    monkeypatch.setattr(
        llm_models,
        "analysis_client",
        lambda model=None, timeout_s=20.0: (fake_client, "qwen3.8-27b"),
    )

    q1 = QueuedNotification(id="1", received_at=100.0, request=NotificationRequest(message="Milk arrived"))
    q2 = QueuedNotification(id="2", received_at=101.0, request=NotificationRequest(message="Doorbell rang"))

    summary = summarise_batch_with_llm([q1, q2])
    assert summary == "Two notifications received while away."
    assert fake_client.chat.completions.create.called


def test_interpret_notification_local_backend(monkeypatch):
    """When CONVERSATION_BACKEND="local", interpretation uses local analysis client without HF token."""
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.delenv("HF_TOKEN", raising=False)

    fake_client = MagicMock()
    fake_interpreted = InterpretedNotification(text="Front door opened just now.")
    fake_client.chat.completions.create.return_value = fake_interpreted

    monkeypatch.setattr(
        llm_models,
        "analysis_client",
        lambda model=None, timeout_s=20.0: (fake_client, "qwen3.8-27b"),
    )

    req = NotificationRequest(message="Front door opened")
    text = interpret_notification_with_llm(req, None)
    assert text == "Front door opened just now."
    assert fake_client.chat.completions.create.called


def test_notifications_cloud_no_token_returns_none(monkeypatch, tmp_path):
    """In cloud mode with no HF token, functions return None cleanly."""
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    req = NotificationRequest(message="Hello")
    assert classify_notification(req) is None
    assert interpret_notification_with_llm(req, None) is None
    q = QueuedNotification(id="1", received_at=100.0, request=req)
    assert summarise_batch_with_llm([q]) is None

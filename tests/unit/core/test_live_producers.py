"""M59.2 + M59.3 — contract tests for the two live-pipeline producers.

These cover the producer side of the M59 file-backed contracts:

  * bin/transcript_to_motion.py (M59.2) — every heard USER utterance, with
    or without an LLM categorisation, is appended to the transcript ring.
  * bin/conv_motorless.py (M59.3) — the active realtime backend identity is
    published, plus the conv pidfile is written at startup.

No test imports ``reachy_mini_conversation_app`` (it lives in ~/refs, not
installed) and none touches motors or the network: ``categorise``,
``enqueue`` and the conv ``run`` entrypoint are all monkeypatched.

The two bin scripts are run as files, not installed modules, so we load
them by absolute path with importlib (matching how they're actually
launched).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.llm.llm_models import read_current_model

BIN_DIR = Path(__file__).resolve().parents[3] / "bin"

# Pin the active model id deterministically (read_current_model honours
# MODEL_NAME env first) so the appended events have a stable, known model.
EXPECTED_MODEL = "google/gemma-4-26B-A4B-it"


def _load_bin(name: str) -> ModuleType:
    """Spec-load a bin/<name>.py script by absolute path."""
    path = BIN_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_bin_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def t2m(monkeypatch, tmp_path):
    """The transcript bridge with the transcript file redirected to tmp."""
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(tmp_path / "transcript.jsonl"))
    monkeypatch.setenv("MODEL_NAME", EXPECTED_MODEL)
    return _load_bin("transcript_to_motion")


@pytest.fixture
def conv(monkeypatch, tmp_path):
    """The motor-free conv launcher with backend + pidfile redirected."""
    monkeypatch.setenv("REACHY_CONV_BACKEND_FILE", str(tmp_path / "backend.json"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    return _load_bin("conv_motorless")


class _FakeDesire:
    def __init__(self, intent, primitives, intensity, announce_text):
        self.intent = intent
        self.primitives = primitives
        self.intensity = intensity
        self.announce_text = announce_text


# --- M59.2: transcript + categorisation feed ---------------------------


def test_handle_appends_categorised_event(t2m, monkeypatch):
    desire = _FakeDesire("happy", ["nod", "wiggle"], 0.7, "yay!")
    monkeypatch.setattr(t2m, "categorise", lambda text: desire)
    enqueued = []
    monkeypatch.setattr(t2m, "enqueue", lambda d: enqueued.append(d))

    t2m.handle("Can you hear me, Richie?")

    events = live_contracts.read_transcript_events()
    assert len(events) == 1
    ev = events[0]
    assert ev["text"] == "Can you hear me, Richie?"
    assert ev["role"] == "user"
    assert ev["intent"] == "happy"
    assert ev["primitives"] == ["nod", "wiggle"]
    assert ev["intensity"] == 0.7
    assert ev["announce_text"] == "yay!"
    assert ev["model"] == EXPECTED_MODEL == read_current_model()
    assert ev["latency_s"] is not None
    # categorised path still enqueues.
    assert enqueued == [desire]


def test_handle_appends_event_when_llm_returns_none(t2m, monkeypatch):
    monkeypatch.setattr(t2m, "categorise", lambda text: None)
    monkeypatch.setattr(t2m, "enqueue", lambda d: pytest.fail("should not enqueue"))

    t2m.handle("just some chatter")

    events = live_contracts.read_transcript_events()
    assert len(events) == 1
    ev = events[0]
    assert ev["text"] == "just some chatter"
    assert ev["intent"] is None
    assert ev["primitives"] == []
    assert ev["intensity"] is None
    assert ev["announce_text"] is None
    assert ev["latency_s"] is not None
    assert ev["model"] == EXPECTED_MODEL == read_current_model()


def test_handle_empty_text_appends_nothing(t2m, monkeypatch):
    monkeypatch.setattr(t2m, "categorise", lambda text: pytest.fail("not called"))
    t2m.handle("   ")
    assert live_contracts.read_transcript_events() == []


def test_handle_append_failure_never_breaks_bridge(t2m, monkeypatch):
    desire = _FakeDesire("calm", [], 0.1, None)
    monkeypatch.setattr(t2m, "categorise", lambda text: desire)
    enqueued = []
    monkeypatch.setattr(t2m, "enqueue", lambda d: enqueued.append(d))

    def _boom(**kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(live_contracts, "append_transcript_event", _boom)
    # Must not raise into the tail loop — and the bridge's real job still gets
    # done: the categorised motion is enqueued despite the transcript-append
    # failing (the append is best-effort, not load-bearing).
    t2m.handle("still standing")
    assert enqueued == [desire]


# --- M59.3: conv backend identity + pidfile ----------------------------


def test_resolve_backend_identity_known_providers(conv):
    assert conv._resolve_backend_identity("huggingface")["display"] == "Hugging Face"
    assert conv._resolve_backend_identity("openai")["display"] == "OpenAI Realtime"
    assert conv._resolve_backend_identity("gemini")["display"] == "Gemini Live"
    # backend key echoes the provider verbatim.
    assert conv._resolve_backend_identity("huggingface")["backend"] == "huggingface"


def test_resolve_backend_identity_unknown_provider(conv):
    ident = conv._resolve_backend_identity("acme-rt")
    assert ident["backend"] == "acme-rt"
    assert ident["display"] == "acme-rt"


def test_publish_backend_identity_writes_readable_payload(conv):
    conv._publish_backend_identity(
        "huggingface", model="some-model", connection_mode="deployed"
    )
    payload = live_contracts.read_conv_backend()
    assert payload is not None
    assert payload["backend"] == "huggingface"
    assert payload["display"] == "Hugging Face"
    assert payload["model"] == "some-model"
    assert payload["connection_mode"] == "deployed"


def test_publish_backend_identity_best_effort(conv, monkeypatch):
    def _boom(**kwargs):
        raise RuntimeError("nope")

    monkeypatch.setattr(live_contracts, "write_conv_backend", _boom)
    # Best-effort: must not raise.
    conv._publish_backend_identity("gemini")


def test_conv_pidfile_written_and_cleared(conv):
    live_contracts.write_conv_pid()
    assert live_contracts.read_conv_pid() is not None
    live_contracts.clear_conv_pid()
    assert live_contracts.read_conv_pid() is None

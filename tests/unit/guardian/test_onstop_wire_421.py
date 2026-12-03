"""#421 — guardian wires listener on_stop to a turn-end handler."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ORCH = (
    REPO / "reachy_subconscious_expression_app" / "guardian" / "orchestrator.py"
)


def test_on_stop_wired():
    src = ORCH.read_text()
    assert "def _on_stop_event" in src
    assert "on_stop=self._on_stop_event" in src
    # ends the turn via terminate_conv
    block = src.split("def _on_stop_event", 1)[1].split("def _on_wake_event", 1)[0]
    assert "terminate_conv" in block


def test_stop_event_calls_terminate():
    import types

    import reachy_subconscious_expression_app.guardian.orchestrator as orch

    g = object.__new__(orch.Guardian)
    calls = {}
    g.state = types.SimpleNamespace(current=types.SimpleNamespace(value="LISTENING"))
    g.terminate_conv = lambda reason="manual": calls.setdefault("reason", reason) or True
    orch.Guardian._on_stop_event(g, "stop", 1.0)
    assert calls["reason"] == "stop-word"
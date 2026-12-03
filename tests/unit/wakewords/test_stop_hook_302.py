"""#302 — non-LLM stop hook (listener on_stop + LocalPipeline.stop_turn).

Model-free: does not require the bundled wake-word models, so it runs
even when they are not installed.
"""

from __future__ import annotations

from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener


# --- #302: non-LLM stop hook ----------------------------------------------


def test_listener_accepts_on_stop_hook():
    calls = []
    listener = WakeWordListener(
        "okay_nabu",
        on_detected=lambda *a: None,
        on_stop=lambda name, score: calls.append((name, score)),
    )
    assert listener.on_stop is not None
    # Simulate the stop-word dispatch path without audio.
    listener.on_stop("stop", 1.0)
    assert calls == [("stop", 1.0)]


def test_listener_on_stop_defaults_none():
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    assert listener.on_stop is None

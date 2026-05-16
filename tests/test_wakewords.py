"""Contract tests for M7 — wake-word registry + listener scaffold."""

from __future__ import annotations

import threading
import time

import pytest

from reachy_subconscious_expression_app.wakewords import registry
from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener


# ---- registry ------------------------------------------------------------

def test_models_dir_present():
    assert registry.MODELS_DIR.exists(), \
        "wakeword models dir missing; was the copy step done?"


def test_list_models_returns_all_bundled():
    models = registry.list_models()
    # We bundled 9 models (8 wake + 1 stop) from the HA app refs.
    expected = {"okay_nabu", "alexa", "hey_luna", "hey_mycroft",
                "okay_computer", "hey_home_assistant",
                "choo_choo_homie", "hey__monster", "stop"}
    assert expected.issubset(set(models)), \
        f"missing wake models: {expected - set(models)}"


def test_stop_word_flagged():
    models = registry.list_models()
    assert "stop" in models
    assert models["stop"].is_stop_word is True
    for name, m in models.items():
        if name != "stop":
            assert m.is_stop_word is False


def test_each_model_has_weights_present():
    models = registry.list_models()
    for name, m in models.items():
        assert m.config_path.exists()
        assert m.weights_path.exists()


def test_each_model_classified_to_known_library():
    models = registry.list_models()
    for name, m in models.items():
        assert m.library in ("microWakeWord", "openWakeWord")


def test_default_wake_word_is_okay_nabu():
    assert registry.DEFAULT_WAKE == "okay_nabu"


def test_load_unknown_name_raises():
    with pytest.raises(ValueError):
        registry.load("not_a_real_wakeword")


def test_load_real_model_returns_detector():
    """Actually load okay_nabu through pymicro_wakeword. Skips if lib absent."""
    try:
        det = registry.load("okay_nabu")
    except ImportError:
        pytest.skip("pymicro_wakeword not installed")
    assert det is not None
    # API: detector must expose process_streaming
    assert hasattr(det, "process_streaming")


# ---- listener ------------------------------------------------------------

def test_listener_constructs_without_starting():
    fired: list = []
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: fired.append(a))
    assert listener.model_name == "okay_nabu"
    assert listener._thread is None


def test_listener_idempotent_start_warns_not_crash():
    # We don't actually want to spin up audio in a test; mock the run loop.
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    listener._thread = threading.Thread(target=lambda: time.sleep(0.5))
    listener._thread.start()
    # Second start should not raise, even though one is already "running"
    listener.start()
    listener._thread.join(timeout=1)


def test_listener_stop_when_never_started_is_noop():
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    listener.stop()  # should not raise


def test_listener_run_handles_missing_audio_lib(monkeypatch):
    """If sounddevice isn't importable, _loop should log + return without crashing."""
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)

    # Force the import inside _loop to fail.
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "sounddevice":
            raise ImportError("forced for test")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    listener._loop()  # should return cleanly, not raise


def test_listener_run_handles_unknown_model():
    listener = WakeWordListener("nonexistent_xyz", on_detected=lambda *a: None)
    listener._loop()  # should return cleanly, log the error

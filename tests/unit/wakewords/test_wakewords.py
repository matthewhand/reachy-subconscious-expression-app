"""Contract tests for M7 — wake-word registry + listener scaffold."""

from __future__ import annotations

import json
from pathlib import Path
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
                "choo_choo_homie", "hey_monster", "stop"}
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


def test_listener_unload_models_disarms_and_clears_wanted():
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    assert listener.models_wanted() is True
    assert listener.is_armed() is True
    listener.unload_models()
    assert listener.models_wanted() is False
    assert listener.is_armed() is False
    listener.load_models()
    assert listener.models_wanted() is True
    # load does not auto-resume — arm is a separate Sleep-policy call
    assert listener.is_armed() is False
    listener.resume()
    assert listener.is_armed() is True


# ---- multi-model wake-up (default pair: okay_nabu + okay_computer) -------

def test_listener_single_string_backcompat():
    """Old call-site: positional string is normalised into a 1-element list."""
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    assert listener.model_names == ["okay_nabu"]
    # .model_name preserved for log scrapers / existing readers.
    assert listener.model_name == "okay_nabu"


def test_listener_accepts_list_of_models():
    listener = WakeWordListener(
        ["okay_nabu", "okay_computer"], on_detected=lambda *a: None,
    )
    assert listener.model_names == ["okay_nabu", "okay_computer"]
    assert listener.model_name == "okay_nabu"  # first one wins for back-compat


def test_listener_empty_list_raises():
    with pytest.raises(ValueError):
        WakeWordListener([], on_detected=lambda *a: None)


class _FakeDetector:
    """Deterministic detector: fires once its call count reaches ``fire_on``.

    ``calls`` stands in for the real MicroWakeWord probability accumulator that
    climbs across frames. ``reset()`` clears it back to zero — mirroring the
    library's ``reset()`` the listener calls on the disarm→arm edge — and is
    counted so tests can assert it ran.
    """

    def __init__(self, fire_on: int | None = None):
        self.calls = 0
        self.fire_on = fire_on  # None → never fires
        self.reset_calls = 0

    def process_streaming(self, features):
        self.calls += 1
        return self.fire_on is not None and self.calls >= self.fire_on

    def reset(self):
        self.reset_calls += 1
        self.calls = 0


def _run_loop_with_fake_audio(
    listener: WakeWordListener,
    detectors_by_name: dict[str, _FakeDetector],
    n_frames: int = 5,
    monkeypatch=None,
    frame_hook=None,
) -> None:
    """Drive _loop() with a fake mic/frontend and pre-baked detectors.

    Stops itself after ``n_frames`` so the loop exits cleanly. ``frame_hook``,
    if given, is called as ``frame_hook(frame_n)`` at the START of each read()
    (1-based) so a test can pause/resume the listener mid-loop.
    """
    import sys
    import types

    import numpy as np

    # Fake sounddevice with an InputStream context manager that yields
    # n_frames before the listener flips its stop event.
    frame_counter = {"n": 0}

    class _FakeStream:
        def __init__(self, *_a, **_kw): pass
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def read(self, block_size):
            frame_counter["n"] += 1
            if frame_hook is not None:
                frame_hook(frame_counter["n"])
            if frame_counter["n"] >= n_frames:
                listener._stop.set()
            # Listener calls audio.flatten() + .tobytes(), so we need a
            # numpy-shaped buffer (block_size, 1) of int16.
            return (np.zeros((block_size, 1), dtype=np.int16), False)

    fake_sd = types.ModuleType("sounddevice")
    fake_sd.InputStream = _FakeStream  # type: ignore[attr-defined]

    class _FakeFrontend:
        def process_samples(self, pcm):
            return [0.0] * 40  # non-empty features

    fake_pmf = types.ModuleType("pymicro_features")
    fake_pmf.MicroFrontend = _FakeFrontend  # type: ignore[attr-defined]

    # The listener now uses pymicro_wakeword.MicroWakeWordFeatures (a
    # generator that wraps the frontend + handles 10ms buffering + the
    # (1, 1, N) reshape). Stub it to yield ONE feature per call so tests
    # produce predictable detector-call counts.
    class _FakeFeaturesGen:
        def process_streaming(self, pcm):
            yield np.zeros((1, 1, 40), dtype=np.float32)

    fake_pmw = types.ModuleType("pymicro_wakeword")
    fake_pmw.MicroWakeWordFeatures = _FakeFeaturesGen  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    monkeypatch.setitem(sys.modules, "pymicro_features", fake_pmf)
    monkeypatch.setitem(sys.modules, "pymicro_wakeword", fake_pmw)

    # Stub the registry loader so each named model resolves to its fake.
    def _fake_load(name, models_dir=None):
        if name not in detectors_by_name:
            raise ValueError(f"unknown wake model {name!r}")
        return detectors_by_name[name]

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.wakewords.listener.wakeword_registry.load",
        _fake_load,
    )

    # No-op ambient-noise publisher so we don't spawn its background thread.
    class _NoopPublisher:
        def start(self): pass
        def stop(self): pass
        def update_rms(self, rms): pass

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.wakewords.listener.ambient_noise.get_publisher",
        lambda: _NoopPublisher(),
    )

    listener._loop()


def test_listener_fans_features_to_all_loaded_detectors(monkeypatch):
    """Both detectors must see process_streaming calls from the same loop."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["okay_nabu", "okay_computer"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    nabu = _FakeDetector(fire_on=None)
    computer = _FakeDetector(fire_on=None)
    _run_loop_with_fake_audio(
        listener,
        {"okay_nabu": nabu, "okay_computer": computer},
        n_frames=4,
        monkeypatch=monkeypatch,
    )
    # Each detector should have been called once per frame fed (no early exit
    # since none fired). Allow off-by-one because the stop flips on frame N.
    assert nabu.calls >= 2
    assert computer.calls >= 2
    assert fired == []  # neither detector fired


def test_listener_passes_triggering_model_name_to_callback(monkeypatch):
    """When okay_computer fires, callback must receive 'okay_computer'."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["okay_nabu", "okay_computer"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    # okay_nabu never fires; okay_computer fires on its 2nd call.
    nabu = _FakeDetector(fire_on=None)
    computer = _FakeDetector(fire_on=2)
    _run_loop_with_fake_audio(
        listener,
        {"okay_nabu": nabu, "okay_computer": computer},
        n_frames=6,
        monkeypatch=monkeypatch,
    )
    assert any(name == "okay_computer" for name, _ in fired), \
        f"expected okay_computer in {fired}"
    assert all(name != "okay_nabu" for name, _ in fired), \
        f"okay_nabu should not have fired: {fired}"


def test_listener_warns_and_skips_one_failed_model(monkeypatch, caplog):
    """1 valid + 1 unknown → loop continues with the valid one, no crash."""
    fired: list = []
    listener = WakeWordListener(
        ["okay_nabu", "nonexistent_xyz"],
        on_detected=lambda *a: fired.append(a),
    )
    nabu = _FakeDetector(fire_on=None)
    # _fake_load raises for unknown names → that model is skipped.
    with caplog.at_level("WARNING", logger="wakeword-listener"):
        _run_loop_with_fake_audio(
            listener,
            {"okay_nabu": nabu},
            n_frames=3,
            monkeypatch=monkeypatch,
        )
    assert nabu.calls >= 1, "valid detector should still have run"
    assert any("nonexistent_xyz" in rec.message for rec in caplog.records), \
        "expected a WARN mentioning the skipped model"


def test_listener_all_failed_models_exits_loop_cleanly(monkeypatch, caplog):
    """If every model fails to load, _loop logs error + returns (no crash)."""
    listener = WakeWordListener(
        ["nonexistent_a", "nonexistent_b"],
        on_detected=lambda *a: None,
    )
    with caplog.at_level("ERROR", logger="wakeword-listener"):
        # detectors_by_name empty → _fake_load raises for every name.
        _run_loop_with_fake_audio(
            listener,
            {},
            n_frames=3,
            monkeypatch=monkeypatch,
        )
    assert any("no wake models loaded" in rec.message for rec in caplog.records)


def test_listener_global_cooldown_blocks_sibling_same_frame(monkeypatch):
    """If both detectors fire in the same window, only one callback fires."""
    fired: list = []
    listener = WakeWordListener(
        ["okay_nabu", "okay_computer"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    # Both fire on their first call; iteration order is the list order,
    # so okay_nabu wins and okay_computer is suppressed by COOLDOWN_S.
    nabu = _FakeDetector(fire_on=1)
    computer = _FakeDetector(fire_on=1)
    _run_loop_with_fake_audio(
        listener,
        {"okay_nabu": nabu, "okay_computer": computer},
        n_frames=2,
        monkeypatch=monkeypatch,
    )
    assert len(fired) == 1, f"expected exactly one callback, got {fired}"
    assert fired[0][0] == "okay_nabu"


# ---- M59.7: arm / disarm (wake-word pause during conversation) ------------

def test_listener_armed_by_default():
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    assert listener.is_armed() is True


def test_listener_pause_resume_toggles_armed():
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    listener.pause()
    assert listener.is_armed() is False
    listener.resume()
    assert listener.is_armed() is True


def test_listener_pause_resume_are_idempotent():
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    listener.pause()
    listener.pause()
    assert listener.is_armed() is False
    listener.resume()
    listener.resume()
    assert listener.is_armed() is True


def test_disarmed_loop_does_not_route_frames_to_detectors(monkeypatch):
    """While paused, the loop keeps draining the stream but must NOT call the
    detectors — so a detector that would otherwise fire never does."""
    fired: list = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # Would fire on its first call if it were ever reached.
    nabu = _FakeDetector(fire_on=1)
    listener.pause()  # disarm before the loop runs
    _run_loop_with_fake_audio(
        listener, {"okay_nabu": nabu}, n_frames=5, monkeypatch=monkeypatch,
    )
    assert nabu.calls == 0, "paused listener must not call detectors"
    assert fired == [], "paused listener must not fire the wake callback"


def test_rearm_resets_detectors_so_stale_state_does_not_instant_fire(monkeypatch):
    """Regression (M82): on the disarm→arm edge the loop must reset() every
    detector so a frozen, near-threshold accumulator from conversation start
    can't fire instantly on re-arm.

    Live bug: go_to_sleep slept the robot, sleep() re-armed the wake-word, and
    ~69 ms later a spurious 'okay_nabu' bounced it straight back awake. The fix
    resets the detectors on re-arm; here we drive a pause→resume cycle and check
    reset() ran AND the detector — which would otherwise have crossed threshold
    on its very first post-rearm frame — does NOT fire immediately.
    """
    fired: list = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # Fires once its accumulator reaches 3. With 2 armed frames before the
    # pause, an UN-reset detector would be at 2 and cross to 3 (fire) on the
    # first frame after re-arm. A reset detector restarts from 0 and stays
    # silent through the rest of the run.
    nabu = _FakeDetector(fire_on=3)

    def _hook(frame_n):
        # frames 1-2 armed, 3-4 disarmed, 5-6 armed again.
        if frame_n == 3:
            listener.pause()
        elif frame_n == 5:
            listener.resume()

    _run_loop_with_fake_audio(
        listener,
        {"okay_nabu": nabu},
        n_frames=6,
        monkeypatch=monkeypatch,
        frame_hook=_hook,
    )

    assert nabu.reset_calls >= 1, "detector must be reset on the disarm→arm edge"
    assert fired == [], (
        "stale accumulator must not instant-fire after re-arm: "
        f"got {fired}, calls={nabu.calls}"
    )


# ---- env-driven REACHY_WAKE_MODELS resolution -----------------------------

def test_resolve_wake_models_empty_returns_default_pair():
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        DEFAULT_WAKE_MODELS,
        resolve_wake_models,
    )
    assert resolve_wake_models("") == list(DEFAULT_WAKE_MODELS)
    assert resolve_wake_models("   ") == list(DEFAULT_WAKE_MODELS)


def test_resolve_wake_models_single_value():
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        resolve_wake_models,
    )
    assert resolve_wake_models("hey_mycroft") == ["hey_mycroft"]


def test_resolve_wake_models_csv_pair():
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        resolve_wake_models,
    )
    assert resolve_wake_models("okay_nabu, hey_luna") == [
        "okay_nabu", "hey_luna",
    ]


def test_resolve_wake_models_unknown_name_warns_and_skips(caplog):
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        resolve_wake_models,
    )
    with caplog.at_level("WARNING", logger="guardian"):
        out = resolve_wake_models("okay_nabu,not_a_real_model")
    assert out == ["okay_nabu"]
    assert any("not_a_real_model" in rec.message for rec in caplog.records)


def test_resolve_wake_models_all_unknown_falls_back_to_default(caplog):
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        resolve_wake_models,
    )
    with caplog.at_level("WARNING", logger="guardian"):
        out = resolve_wake_models("ghost_a,ghost_b")
    assert out == ["okay_nabu"]


# ---- registry edge paths (hardening 2026-06-16) ---------------------------
# The bundled-model tests above cover the happy path (all bundled models are
# type "micro"); these synthetic-file tests cover the discovery/classify/
# load EDGE branches that real models never exercise.

def _write_model(d, name, type_=None, with_weights=True, description=None):
    cfg = {}
    if type_ is not None:
        cfg["type"] = type_
    if description is not None:
        cfg["description"] = description
    (d / f"{name}.json").write_text(json.dumps(cfg))
    if with_weights:
        (d / f"{name}.tflite").write_bytes(b"\x00")


def test_classify_open_and_openwakeword_variants(tmp_path):
    _write_model(tmp_path, "a", "open")
    _write_model(tmp_path, "b", "openWakeWord")
    assert registry._classify_library(tmp_path / "a.json") == "openWakeWord"
    assert registry._classify_library(tmp_path / "b.json") == "openWakeWord"


def test_classify_unknown_type_defaults_micro(tmp_path):
    _write_model(tmp_path, "weird", "totally-bogus")
    assert registry._classify_library(tmp_path / "weird.json") == "microWakeWord"


def test_classify_malformed_json_defaults_micro(tmp_path):
    (tmp_path / "bad.json").write_text("{not valid json")
    assert registry._classify_library(tmp_path / "bad.json") == "microWakeWord"


def test_wakemodel_description_reads_config(tmp_path):
    _write_model(tmp_path, "okay_nabu", "micro", description="Okay Nabu")
    models = registry.list_models(tmp_path)
    assert models["okay_nabu"].description == "Okay Nabu"


def test_wakemodel_description_falls_back_to_name_on_bad_path(tmp_path):
    m = registry.WakeModel(
        name="ghost", library="microWakeWord",
        config_path=tmp_path / "does-not-exist.json",
        weights_path=tmp_path / "ghost.tflite", is_stop_word=False)
    assert m.description == "ghost"


def test_list_models_missing_dir_returns_empty():
    assert registry.list_models(Path("/no/such/models/dir")) == {}


def test_list_models_skips_model_without_weights(tmp_path):
    _write_model(tmp_path, "complete", "micro")
    _write_model(tmp_path, "orphan", "micro", with_weights=False)
    models = registry.list_models(tmp_path)
    assert "complete" in models and "orphan" not in models


def test_load_openwakeword_branch(tmp_path, monkeypatch):
    import sys
    import types
    _write_model(tmp_path, "ow", "openWakeWord")
    sentinel = object()

    class _OW:
        @staticmethod
        def from_model(path):
            return sentinel

    fake = types.ModuleType("pyopen_wakeword")
    fake.OpenWakeWord = _OW
    monkeypatch.setitem(sys.modules, "pyopen_wakeword", fake)
    assert registry.load("ow", models_dir=tmp_path) is sentinel

"""Contract tests for M22 — TTS engine abstraction."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.tts import engines as tts


def test_engines_registered():
    assert "espeak" in tts.ENGINES
    assert "piper" in tts.ENGINES
    assert "supertonic" in tts.ENGINES


def test_each_engine_reports_availability():
    for name, eng in tts.ENGINES.items():
        # is_available must return a bool without raising
        assert isinstance(eng.is_available(), bool)


def test_piper_lists_curated_voices():
    voices = tts.list_voices("piper")
    assert "en_US-lessac-low" in voices
    # both male + female options present
    assert any("ryan" in v for v in voices)
    assert any("amy" in v for v in voices)


def test_supertonic_lists_voices():
    assert tts.list_voices("supertonic") == ["M1", "M2", "F1", "F2"]


def test_espeak_no_voices():
    assert tts.list_voices("espeak") == []


def test_get_engine_default_is_piper_or_fallback():
    """Default engine resolves to something available."""
    name, eng = tts.get_engine()
    assert name in tts.ENGINES
    assert eng.is_available()


def test_get_engine_respects_env(monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_TTS_ENGINE", raising=False)
    monkeypatch.setenv("REACHY_TTS_ENGINE", "espeak")
    # Also redirect the config file so a real /tmp/reachy-tts-engine.txt from a
    # live WebUI selection (M22.5 demo) doesn't shadow the env.
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "no-such.txt")
    name, _ = tts.get_engine()
    # espeak is always available
    assert name == "espeak"


def test_get_engine_respects_override():
    name, _ = tts.get_engine(engine_override="espeak")
    assert name == "espeak"


def test_set_selection_writes_file(tmp_path, monkeypatch):
    cfg = tmp_path / "engine.txt"
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", cfg)
    tts.set_selection("supertonic")
    assert cfg.read_text().strip() == "supertonic"


def test_current_selection_payload_shape():
    s = tts.current_selection()
    assert "engine_id" in s
    assert "voice" in s
    assert "available_engines" in s
    assert "voices_by_engine" in s
    assert {e["id"] for e in s["available_engines"]} == {"piper", "supertonic", "espeak", "network"}


def test_espeak_synthesize_smoke(tmp_path, monkeypatch):
    """espeak synth should produce a real wav file."""
    if not tts.EspeakEngine().is_available():
        pytest.skip("espeak not installed")
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    eng = tts.EspeakEngine()
    out = eng.synthesize_to_wav("hello tests")
    assert out is not None
    assert out.exists()
    assert out.stat().st_size > 0


def test_unknown_engine_falls_back_to_default():
    name, eng = tts.get_engine(engine_override="not-a-real-engine")
    # Should fall back via the default chain (piper → ... → espeak)
    assert name in tts.ENGINES
    assert eng.is_available()


# ---- M28 network TTS engine -----------------------------------------------


def test_network_engine_unavailable_without_env(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch.delenv("REACHY_TTS_NETWORK_URL", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    assert NetworkTTSEngine().is_available() is False


def test_network_engine_unavailable_with_url_only(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    assert NetworkTTSEngine().is_available() is False


def test_network_engine_available_when_both_env_set(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    assert NetworkTTSEngine().is_available() is True


def test_network_engine_returns_none_on_http_error(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)

    class _FakeResp:
        content = b""
        def raise_for_status(self):
            raise RuntimeError("simulated 500")

    def fake_post(*a, **kw):
        return _FakeResp()
    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)

    assert NetworkTTSEngine().synthesize_to_wav("hello") is None


def test_network_engine_writes_wav_on_success(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "tts-1-hd")
    monkeypatch.setenv("REACHY_TTS_NETWORK_VOICE", "echo")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)

    captured = {}
    class _OK:
        content = b"RIFFFAKEWAVDATA"
        def raise_for_status(self): pass
    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return _OK()
    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)

    out = NetworkTTSEngine().synthesize_to_wav("hello world")
    assert out is not None
    assert out.exists()
    assert out.read_bytes() == b"RIFFFAKEWAVDATA"
    # Confirms we wire env + payload correctly
    assert captured["json"]["model"] == "tts-1-hd"
    assert captured["json"]["voice"] == "echo"
    assert captured["json"]["input"] == "hello world"
    assert captured["json"]["response_format"] == "wav"
    assert captured["headers"]["Authorization"] == "Bearer fake-key"
    assert captured["url"].endswith("/audio/speech")


def test_network_engine_includes_instructions_when_set(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "speak warmly, slightly amused")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)

    captured = {}
    class _OK:
        content = b"WAV"
        def raise_for_status(self): pass
    import httpx
    monkeypatch.setattr(httpx, "post", lambda u, **kw: (captured.update(kw), _OK())[1])

    NetworkTTSEngine().synthesize_to_wav("hello")
    assert captured["json"]["instructions"] == "speak warmly, slightly amused"


def test_get_engine_picks_network_when_selected_and_available(monkeypatch):
    """Failover chain: if 'network' is the user's choice AND env is set,
    we get network. If env is missing, we fall through to piper/espeak."""
    from reachy_subconscious_expression_app.tts.engines import get_engine
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake")
    eid, _eng = get_engine("network")
    assert eid == "network"


def test_get_engine_falls_through_when_network_unavailable(monkeypatch):
    from reachy_subconscious_expression_app.tts.engines import get_engine
    monkeypatch.delenv("REACHY_TTS_NETWORK_URL", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    # Asking for network when env is missing should land somewhere else
    eid, _eng = get_engine("network")
    assert eid != "network"
    assert eid in {"piper", "supertonic", "espeak"}


def test_network_engine_in_registry():
    from reachy_subconscious_expression_app.tts.engines import ENGINES
    assert "network" in ENGINES


# ---- M22 cascade: piper → supertonic → espeak ------------------------------


def _isolate_selection(monkeypatch, tmp_path):
    """Strip env + WebUI file selections so get_engine() walks pure defaults."""
    for var in (
        "REACHY_TTS_ENGINE",
        "REACHY_TTS_NETWORK_URL",
        "REACHY_TTS_NETWORK_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "no-such.txt")


def test_get_engine_falls_back_to_supertonic_when_piper_unavailable(
    monkeypatch, tmp_path
):
    """If piper.is_available()=False but supertonic.is_available()=True,
    the default cascade must pick supertonic (not skip straight to espeak)."""
    _isolate_selection(monkeypatch, tmp_path)
    monkeypatch.setattr(tts.ENGINES["piper"], "is_available", lambda: False)
    monkeypatch.setattr(tts.ENGINES["supertonic"], "is_available", lambda: True)
    name, eng = tts.get_engine()
    assert name == "supertonic", (
        f"expected supertonic fallback after piper, got {name!r}"
    )


def test_get_engine_falls_back_to_espeak_when_piper_and_supertonic_unavailable(
    monkeypatch, tmp_path
):
    """When both neural engines are unavailable, espeak is the final fallback."""
    _isolate_selection(monkeypatch, tmp_path)
    monkeypatch.setattr(tts.ENGINES["piper"], "is_available", lambda: False)
    monkeypatch.setattr(tts.ENGINES["supertonic"], "is_available", lambda: False)
    name, _eng = tts.get_engine()
    assert name == "espeak"


# ---- M24 bug10: bounded WAV cache eviction ---------------------------------
#
# Regression tests for the unbounded /dev/shm/reachy_tts (or /tmp/reachy_tts)
# growth: every unique utterance wrote a new WAV with no eviction, leaking RAM
# on the continuously-speaking subconscious. _enforce_cache_budget() now evicts
# oldest-first once the cache exceeds a size/count cap, while NEVER deleting the
# file just written. These tests FAIL on the pre-fix code (no eviction at all).


def _make_wav(path: Path, size: int, mtime: float) -> Path:
    """Create a dummy *.wav of `size` bytes with a fixed mtime."""
    path.write_bytes(b"\0" * size)
    os.utime(path, (mtime, mtime))
    return path


def test_cache_size_cap_evicts_oldest_first(monkeypatch, tmp_path):
    """Once the size budget is blown, oldest files go first; the just-written
    file (passed as `keep`) survives."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    # 1 MiB budget, count cap disabled so we isolate the size dimension.
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "1")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "0")

    mib = 1024 * 1024
    # Four 400KiB files, ascending age (a oldest → d newest/just-written).
    a = _make_wav(tmp_path / "a.wav", 400 * 1024, mtime=1000)
    b = _make_wav(tmp_path / "b.wav", 400 * 1024, mtime=2000)
    c = _make_wav(tmp_path / "c.wav", 400 * 1024, mtime=3000)
    d = _make_wav(tmp_path / "d.wav", 400 * 1024, mtime=4000)  # the new write

    tts._enforce_cache_budget(keep=d)

    # Total was 1600KiB > 1MiB. Evicting a (oldest) leaves 1200KiB (still over),
    # evicting b leaves 800KiB (under). So a,b go; c,d stay; d (keep) survives.
    assert not a.exists()
    assert not b.exists()
    assert c.exists()
    assert d.exists()
    remaining = sum(p.stat().st_size for p in tmp_path.glob("*.wav"))
    assert remaining <= mib


def test_cache_count_cap_evicts_oldest_first(monkeypatch, tmp_path):
    """Count cap evicts the oldest files down to the limit; keep survives."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")  # size disabled
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "3")

    files = []
    for i in range(6):
        files.append(_make_wav(tmp_path / f"f{i}.wav", 10, mtime=1000 + i))
    newest = files[-1]

    tts._enforce_cache_budget(keep=newest)

    survivors = sorted(p.name for p in tmp_path.glob("*.wav"))
    # 6 files, cap 3 → 3 oldest (f0,f1,f2) evicted, 3 newest (f3,f4,f5) remain.
    assert survivors == ["f3.wav", "f4.wav", "f5.wav"]
    assert newest.exists()


def test_cache_keep_survives_even_if_it_alone_exceeds_budget(monkeypatch, tmp_path):
    """A single utterance larger than the whole budget must NOT be deleted —
    we never evict the file we just wrote."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "1")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "0")

    old = _make_wav(tmp_path / "old.wav", 100 * 1024, mtime=1000)
    big = _make_wav(tmp_path / "big.wav", 3 * 1024 * 1024, mtime=2000)  # 3MiB keep

    tts._enforce_cache_budget(keep=big)

    # old gets evicted; big survives despite being 3x the budget on its own.
    assert not old.exists()
    assert big.exists()


def test_cache_under_budget_evicts_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "32")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "256")

    a = _make_wav(tmp_path / "a.wav", 1024, mtime=1000)
    b = _make_wav(tmp_path / "b.wav", 1024, mtime=2000)
    tts._enforce_cache_budget(keep=b)
    assert a.exists() and b.exists()


def test_cache_disabled_when_both_caps_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "0")
    for i in range(10):
        _make_wav(tmp_path / f"f{i}.wav", 1024 * 1024, mtime=1000 + i)
    tts._enforce_cache_budget(keep=tmp_path / "f9.wav")
    assert len(list(tmp_path.glob("*.wav"))) == 10  # nothing evicted


def test_cache_budget_tolerates_missing_dir(monkeypatch, tmp_path):
    """If the cache dir vanished, enforcement is a silent no-op (never raises)."""
    gone = tmp_path / "vanished"
    monkeypatch.setattr(tts, "_out_dir", lambda: gone)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "1")
    # Must not raise even though `gone` does not exist — and it must be a true
    # no-op: enforcement must not create the directory as a side effect.
    tts._enforce_cache_budget(keep=gone / "x.wav")
    assert not gone.exists()


def test_cache_budget_tolerates_concurrent_unlink(monkeypatch, tmp_path):
    """A file unlinked between glob and unlink must not raise."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "1")
    victim = _make_wav(tmp_path / "victim.wav", 10, mtime=1000)
    keep = _make_wav(tmp_path / "keep.wav", 10, mtime=2000)

    real_unlink = Path.unlink

    def racey_unlink(self, *a, **kw):
        # Simulate the file disappearing first (concurrent cleanup).
        if self == victim and victim.exists():
            real_unlink(self)
        # Now the "real" eviction call hits an already-gone path → ENOENT.
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", racey_unlink)
    tts._enforce_cache_budget(keep=keep)  # must not raise
    assert keep.exists()
    assert not victim.exists()


def test_cache_max_mb_malformed_env_uses_default(monkeypatch, tmp_path):
    """A non-numeric REACHY_TTS_CACHE_MAX_MB must not crash synthesis."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "not-a-number")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "not-a-number")
    a = _make_wav(tmp_path / "a.wav", 1024, mtime=1000)
    tts._enforce_cache_budget(keep=a)  # default 32MiB/256 → nothing evicted
    assert a.exists()


def test_espeak_synth_enforces_cache_and_keeps_new_file(tmp_path, monkeypatch):
    """End-to-end via the real espeak engine: synthesizing past the cap evicts
    older WAVs but keeps the freshly synthesized one. Skips if espeak absent."""
    if not tts.EspeakEngine().is_available():
        pytest.skip("espeak not installed")
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "2")

    # Pre-seed three OLD wavs so the cache is already over the count cap.
    for i in range(3):
        _make_wav(tmp_path / f"stale{i}.wav", 50, mtime=1000 + i)

    eng = tts.EspeakEngine()
    out = eng.synthesize_to_wav("bounded cache regression")
    assert out is not None
    assert out.exists()  # the just-written file always survives
    assert out.stat().st_size > 0
    # Cap is 2 → at most 2 wavs remain, and the new one is one of them.
    wavs = list(tmp_path.glob("*.wav"))
    assert len(wavs) <= 2
    assert out in wavs


def test_network_synth_enforces_cache_and_keeps_new_file(monkeypatch, tmp_path):
    """End-to-end via the network engine (httpx mocked, no hardware): the
    synthesized WAV survives while older cache entries are evicted past the cap.

    Also asserts a cache HIT still returns the cached path."""
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import reachy_subconscious_expression_app.tts.engines as eng_mod

    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "2")

    # Pre-seed three stale wavs (older than anything we synth now).
    for i in range(3):
        _make_wav(tmp_path / f"stale{i}.wav", 50, mtime=1000 + i)

    class _OK:
        content = b"RIFFnetworkdata"
        def raise_for_status(self):  # noqa: D401
            pass

    calls = {"n": 0}

    def fake_post(*a, **kw):
        calls["n"] += 1
        return _OK()

    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)

    eng = NetworkTTSEngine()
    out = eng.synthesize_to_wav("hello bounded cache")
    assert out is not None
    assert out.exists()
    wavs = list(tmp_path.glob("*.wav"))
    assert len(wavs) <= 2
    assert out in wavs
    assert calls["n"] == 1

    # Cache HIT: same text+voice returns the cached path without re-POSTing,
    # and the file is still present (reuse-on-hit preserved).
    out2 = eng.synthesize_to_wav("hello bounded cache")
    assert out2 == out
    assert out2.exists()
    assert calls["n"] == 1  # no second HTTP call → served from cache


def _net_env(monkeypatch, tmp_path):
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "tts-1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_VOICE", "echo")
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)


def test_network_engine_rejects_empty_body(monkeypatch, tmp_path):
    """A 200 with an EMPTY body must NOT be cached + returned (it would block the
    espeak fallback and be served forever)."""
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import httpx
    _net_env(monkeypatch, tmp_path)

    class _Empty:
        content = b""
        headers = {"content-type": "audio/wav"}
        def raise_for_status(self): pass

    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Empty())
    assert NetworkTTSEngine().synthesize_to_wav("hi") is None
    assert list(tmp_path.glob("network-*.wav")) == []   # nothing cached


def test_network_engine_rejects_json_error_body(monkeypatch, tmp_path):
    """A 200 with a JSON/HTML error body (common from proxies on quota/format
    errors) must be rejected, not cached as a .wav."""
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    import httpx
    _net_env(monkeypatch, tmp_path)

    class _Err:
        content = b'{"error": "quota exceeded"}'
        headers = {"content-type": "application/json"}
        def raise_for_status(self): pass

    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Err())
    assert NetworkTTSEngine().synthesize_to_wav("hi") is None


def test_espeak_uses_dashdash_separator(tmp_path, monkeypatch):
    """espeak must receive a -- before the text so a desire/preview that starts
    with '-' is spoken, not parsed as espeak flags (the guaranteed fallback must
    never fail on benign input)."""
    import subprocess
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    captured = {}

    def fake_run(args, **kw):
        captured["args"] = list(args)
        # write a fake wav at the -w output path so synth returns it
        out = args[args.index("-w") + 1]
        open(out, "wb").write(b"RIFFxxxx")

        class _R:
            returncode = 0
        return _R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    tts.EspeakEngine().synthesize_to_wav("-weird leading dash")
    a = captured["args"]
    assert "--" in a
    assert a.index("--") < a.index("-weird leading dash")   # text after the --

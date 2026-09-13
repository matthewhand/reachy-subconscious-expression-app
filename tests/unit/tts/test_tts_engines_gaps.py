"""Contract tests for the untested corners of tts/engines.py.

Complements test_tts_engines.py / test_announce_instructions.py. Pins:

  * _out_dir() candidate fallback when tmpfs dirs are unwritable
  * _enforce_cache_budget() race/error tolerance (resolve/stat/unlink fail)
  * espeak engine failure modes + cache-hit short-circuit
  * piper engine body: voice-id parsing, HF download mapping, voice cache,
    synth success/failure/empty-output — all with fake piper/huggingface_hub
  * supertonic engine body: lazy singleton load, synth success/failure
  * network engine: unavailable short-circuit, httpx-missing, write failure
  * get_engine() cascade edges: unreadable config file, duplicate dedupe,
    nothing-available last resort
  * speak(): empty text, success, sink-result propagation, espeak fallback,
    total failure, and no espeak-retries-espeak loop
  * current_selection() default-voice resolution per engine

Fully offline: subprocess, httpx, and the neural model loaders are mocked;
no audio is played and no binaries are assumed working.
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.tts import engines as tts


def _make_wav(path: Path, size: int, mtime: float) -> Path:
    path.write_bytes(b"\0" * size)
    os.utime(path, (mtime, mtime))
    return path


def _isolate_selection(monkeypatch, tmp_path):
    for var in ("REACHY_TTS_ENGINE", "REACHY_TTS_NETWORK_URL", "REACHY_TTS_NETWORK_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "no-such.txt")


# ---- _out_dir() ------------------------------------------------------------


def test_out_dir_returns_existing_ram_or_tmp_dir():
    out = tts._out_dir()
    assert out in (Path("/dev/shm/reachy_tts"), Path("/tmp/reachy_tts"))
    assert out.is_dir()


def test_out_dir_falls_back_to_tempdir_when_candidates_unwritable(monkeypatch):
    """If neither /dev/shm nor /tmp candidate can be created, _out_dir must
    still return a usable directory (tempfile.gettempdir()) — never raise."""
    def deny_mkdir(self, *a, **kw):
        raise PermissionError("read-only fs")

    with monkeypatch.context() as m:
        m.setattr(tts.Path, "mkdir", deny_mkdir)
        out = tts._out_dir()
    assert out == Path(tempfile.gettempdir())


# ---- _enforce_cache_budget() robustness -------------------------------------


def test_cache_budget_survives_resolve_failure(monkeypatch, tmp_path):
    """If Path.resolve() blows up (e.g. fs race), the keep-file comparison
    falls back to plain path equality: keep still survives, eviction still
    happens, nothing raises."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "1")
    old = _make_wav(tmp_path / "old.wav", 10, mtime=1000)
    keep = _make_wav(tmp_path / "keep.wav", 10, mtime=2000)

    def raising_resolve(self, *a, **kw):
        raise RuntimeError("resolve boom")

    with monkeypatch.context() as m:
        m.setattr(tts.Path, "resolve", raising_resolve)
        tts._enforce_cache_budget(keep=keep)  # must not raise

    assert not old.exists()
    assert keep.exists()


def test_cache_budget_skips_files_that_cannot_be_stat_ed(monkeypatch, tmp_path):
    """A file that vanishes (stat fails) between glob and stat is ignored:
    it neither raises nor gets evicted."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "1")
    ghost = _make_wav(tmp_path / "ghost.wav", 10, mtime=500)
    old = _make_wav(tmp_path / "old.wav", 10, mtime=1000)
    keep = _make_wav(tmp_path / "keep.wav", 10, mtime=2000)

    real_stat = tts.Path.stat

    def flaky_stat(self, *a, **kw):
        if self.name == "ghost.wav":
            raise OSError("stat: vanished")
        return real_stat(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(tts.Path, "stat", flaky_stat)
        tts._enforce_cache_budget(keep=keep)  # must not raise

    assert ghost.exists()  # invisible to accounting -> untouched
    assert not old.exists()
    assert keep.exists()


def test_cache_budget_continues_past_unlink_permission_error(monkeypatch, tmp_path):
    """An eviction candidate that can't be unlinked (EACCES) is skipped and
    eviction continues with the next-oldest file."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "0")
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_FILES", "1")
    locked = _make_wav(tmp_path / "locked.wav", 10, mtime=1000)
    old2 = _make_wav(tmp_path / "old2.wav", 10, mtime=1500)
    keep = _make_wav(tmp_path / "keep.wav", 10, mtime=2000)

    real_unlink = tts.Path.unlink

    def stubborn_unlink(self, *a, **kw):
        if self.name == "locked.wav":
            raise PermissionError("immutable")
        return real_unlink(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(tts.Path, "unlink", stubborn_unlink)
        tts._enforce_cache_budget(keep=keep)  # must not raise

    assert locked.exists()       # couldn't be removed — tolerated
    assert not old2.exists()     # eviction proceeded past the failure
    assert keep.exists()


def test_cache_budget_swallows_total_failure(monkeypatch):
    """Even _out_dir() itself exploding must never bubble out of the
    best-effort cache policy."""
    def boom():
        raise RuntimeError("no out dir")

    monkeypatch.setattr(tts, "_out_dir", boom)
    monkeypatch.setenv("REACHY_TTS_CACHE_MAX_MB", "1")
    tts._enforce_cache_budget(keep=None)  # must not raise


# ---- espeak engine failure modes --------------------------------------------


def test_espeak_cache_hit_skips_subprocess(monkeypatch, tmp_path):
    """An already-synthesized utterance is served from cache without ever
    invoking the espeak binary."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    cached = tmp_path / f"espeak-{tts._checksum('cached words', '')}.wav"
    cached.write_bytes(b"RIFFcached")

    def must_not_run(*a, **kw):
        raise AssertionError("subprocess.run must not be called on cache hit")

    monkeypatch.setattr(tts.subprocess, "run", must_not_run)
    assert tts.EspeakEngine().synthesize_to_wav("cached words") == cached


def test_espeak_returns_none_when_binary_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)

    def no_binary(*a, **kw):
        raise FileNotFoundError("espeak: not found")

    monkeypatch.setattr(tts.subprocess, "run", no_binary)
    assert tts.EspeakEngine().synthesize_to_wav("hello") is None


def test_espeak_returns_none_on_nonzero_exit(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)

    class _RC:
        returncode = 1
        stderr = "espeak: voice not found"

    monkeypatch.setattr(tts.subprocess, "run", lambda *a, **kw: _RC())
    assert tts.EspeakEngine().synthesize_to_wav("hello") is None


# ---- piper engine ------------------------------------------------------------


def _fake_piper_modules(monkeypatch, *, piper_voice_cls=None, hf_download=None):
    """Install fake `piper` + `huggingface_hub` modules so no real model
    code runs and no network is touched."""
    piper_mod = types.ModuleType("piper")
    piper_mod.PiperVoice = piper_voice_cls or object
    hf_mod = types.ModuleType("huggingface_hub")
    hf_mod.hf_hub_download = hf_download or (lambda **kw: "/nonexistent")
    monkeypatch.setitem(sys.modules, "piper", piper_mod)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hf_mod)


def test_piper_unavailable_when_import_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "piper", None)  # forces ImportError
    assert tts.PiperEngine().is_available() is False


def test_piper_load_voice_returns_none_when_deps_missing(monkeypatch):
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {})
    monkeypatch.setitem(sys.modules, "piper", None)
    assert tts.PiperEngine()._load_voice("en_US-lessac-low") is None


def test_piper_load_voice_serves_from_cache_without_imports(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {"cached-id": sentinel})
    monkeypatch.setitem(sys.modules, "piper", None)  # imports would fail
    assert tts.PiperEngine()._load_voice("cached-id") is sentinel


@pytest.mark.parametrize("bad_id", ["badformat", "en_US-lessac", "a-b-c-d"])
def test_piper_rejects_malformed_voice_ids(monkeypatch, bad_id):
    """Voice id must be LOCALE-NAME-STYLE (exactly 3 dash-parts)."""
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {})
    _fake_piper_modules(monkeypatch)
    assert tts.PiperEngine()._load_voice(bad_id) is None


def test_piper_voice_id_maps_to_hf_repo_layout(monkeypatch):
    """en_US-amy-low must resolve to en/en_US/amy/low/<id>.onnx[.json] in
    the rhasspy/piper-voices repo. Download failure -> None (no crash)."""
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {})
    requested: list[tuple[str, str]] = []

    def offline_download(repo_id, filename):
        requested.append((repo_id, filename))
        raise RuntimeError("offline")

    _fake_piper_modules(monkeypatch, hf_download=offline_download)
    assert tts.PiperEngine()._load_voice("en_US-amy-low") is None
    assert requested[0] == ("rhasspy/piper-voices", "en/en_US/amy/low/en_US-amy-low.onnx")


def test_piper_load_voice_success_populates_cache(monkeypatch):
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {})
    loaded = object()

    class _FakePiperVoice:
        loads: list = []

        @staticmethod
        def load(onnx, config_path=None):
            _FakePiperVoice.loads.append((onnx, config_path))
            return loaded

    _fake_piper_modules(
        monkeypatch,
        piper_voice_cls=_FakePiperVoice,
        hf_download=lambda repo_id, filename: f"/models/{filename}",
    )
    eng = tts.PiperEngine()
    assert eng._load_voice("en_US-amy-low") is loaded
    assert tts.PiperEngine._voice_cache["en_US-amy-low"] is loaded
    # Second load is a cache hit — PiperVoice.load not called again.
    assert eng._load_voice("en_US-amy-low") is loaded
    assert len(_FakePiperVoice.loads) == 1


def test_piper_synthesize_returns_none_when_voice_unloadable(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    eng = tts.PiperEngine()
    monkeypatch.setattr(eng, "_load_voice", lambda vid: None, raising=False)
    assert eng.synthesize_to_wav("hello") is None


class _FakeVoice:
    """Stands in for a loaded PiperVoice: writes real WAV frames."""

    def __init__(self):
        self.calls = 0

    def synthesize_wav(self, text, wf):
        self.calls += 1
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x01" * 64)


def test_piper_synthesize_writes_wav_and_serves_cache_hit(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    voice = _FakeVoice()
    vid = "xx_XX-fake-low"
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {vid: voice})

    eng = tts.PiperEngine()
    out = eng.synthesize_to_wav("hello piper", voice=vid)
    assert out is not None
    assert out.exists() and out.stat().st_size > 0
    assert out.name.startswith(f"piper-{vid}-")
    assert voice.calls == 1
    # Cache hit: same text+voice -> same path, no re-synthesis.
    assert eng.synthesize_to_wav("hello piper", voice=vid) == out
    assert voice.calls == 1


def test_piper_synthesize_returns_none_when_voice_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)

    class _Boom:
        def synthesize_wav(self, text, wf):
            raise RuntimeError("onnx runtime fell over")

    vid = "xx_XX-boom-low"
    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {vid: _Boom()})
    assert tts.PiperEngine().synthesize_to_wav("hello", voice=vid) is None


def test_piper_synthesize_returns_none_when_output_vanishes(monkeypatch, tmp_path):
    """If the produced file is missing after synthesis, report failure
    (None) rather than handing back a dead path."""
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    vid = "xx_XX-vanish-low"
    expected = tmp_path / f"piper-{vid}-{tts._checksum('gone', vid)}.wav"

    class _Vanishing:
        def synthesize_wav(self, text, wf):
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            expected.unlink()  # file disappears under us (still-open fd)

    monkeypatch.setattr(tts.PiperEngine, "_voice_cache", {vid: _Vanishing()})
    assert tts.PiperEngine().synthesize_to_wav("gone", voice=vid) is None


# ---- supertonic engine -------------------------------------------------------


def test_supertonic_unavailable_when_import_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "supertonic", None)
    assert tts.SupertonicEngine().is_available() is False


def test_supertonic_load_returns_cached_singleton(monkeypatch):
    eng = tts.SupertonicEngine()
    sentinel = object()
    eng._tts = sentinel  # instance attr shadows the class-level None
    assert eng._load() is sentinel


def test_supertonic_load_failure_returns_none(monkeypatch):
    sup_mod = types.ModuleType("supertonic")

    class _BoomTTS:
        def __init__(self, auto_download=False):
            raise RuntimeError("model download failed")

    sup_mod.TTS = _BoomTTS
    monkeypatch.setitem(sys.modules, "supertonic", sup_mod)
    eng = tts.SupertonicEngine()
    assert eng._load() is None


def test_supertonic_load_success_caches_and_auto_downloads(monkeypatch):
    sup_mod = types.ModuleType("supertonic")
    created: list[bool] = []

    class _TTSOK:
        def __init__(self, auto_download=False):
            created.append(auto_download)

    sup_mod.TTS = _TTSOK
    monkeypatch.setitem(sys.modules, "supertonic", sup_mod)
    eng = tts.SupertonicEngine()
    t1 = eng._load()
    t2 = eng._load()
    assert isinstance(t1, _TTSOK)
    assert t1 is t2          # singleton — loaded exactly once
    assert created == [True]  # auto_download=True requested


def test_supertonic_synthesize_returns_none_when_load_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    eng = tts.SupertonicEngine()
    monkeypatch.setattr(eng, "_load", lambda: None, raising=False)
    assert eng.synthesize_to_wav("hello") is None


class _FakeSupertonicTTS:
    def __init__(self, payload=b"RIFFsupertonicdata"):
        self.payload = payload
        self.synth_calls = 0
        self.style_requested = None

    def get_voice_style(self, voice_name):
        self.style_requested = voice_name
        return f"style:{voice_name}"

    def synthesize(self, text, voice_style=None, total_steps=None, speed=None):
        self.synth_calls += 1
        return (b"PCM", 0.5)

    def save_audio(self, wav, path):
        Path(path).write_bytes(self.payload)


def test_supertonic_synthesize_success_default_voice_and_cache_hit(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    fake = _FakeSupertonicTTS()
    eng = tts.SupertonicEngine()
    eng._tts = fake

    out = eng.synthesize_to_wav("hello supertonic")  # no voice -> default M1
    assert out is not None
    assert out.exists() and out.stat().st_size > 0
    assert fake.style_requested == tts.DEFAULT_SUPERTONIC_VOICE
    assert out.name.startswith(f"supertonic-{tts.DEFAULT_SUPERTONIC_VOICE}-")
    assert fake.synth_calls == 1
    # Cache hit: no re-synthesis for the same text+voice.
    assert eng.synthesize_to_wav("hello supertonic") == out
    assert fake.synth_calls == 1


def test_supertonic_synthesize_returns_none_when_model_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)

    class _Boom(_FakeSupertonicTTS):
        def synthesize(self, *a, **kw):
            raise RuntimeError("inference failed")

    eng = tts.SupertonicEngine()
    eng._tts = _Boom()
    assert eng.synthesize_to_wav("hello") is None


def test_supertonic_synthesize_returns_none_on_empty_output(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    eng = tts.SupertonicEngine()
    eng._tts = _FakeSupertonicTTS(payload=b"")  # zero-byte wav
    assert eng.synthesize_to_wav("hello") is None


# ---- network engine edge cases ----------------------------------------------


def test_network_synthesize_short_circuits_when_unconfigured(monkeypatch):
    monkeypatch.delenv("REACHY_TTS_NETWORK_URL", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_KEY", raising=False)
    assert tts.NetworkTTSEngine().synthesize_to_wav("hello") is None


def test_network_synthesize_returns_none_when_httpx_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path)
    monkeypatch.setitem(sys.modules, "httpx", None)  # import httpx -> ImportError
    assert tts.NetworkTTSEngine().synthesize_to_wav("hello") is None


def test_network_synthesize_returns_none_when_wav_write_fails(monkeypatch, tmp_path):
    """HTTP succeeded but the cache dir is gone -> write fails -> None,
    never an exception out of the engine."""
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.setattr(tts, "_out_dir", lambda: tmp_path / "vanished")  # not created

    class _OK:
        content = b"RIFFdata"

        def raise_for_status(self):
            pass

    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _OK())
    assert tts.NetworkTTSEngine().synthesize_to_wav("hello") is None


# ---- get_engine cascade edges -------------------------------------------------


def test_get_engine_tolerates_unreadable_config_file(monkeypatch):
    """An existing-but-unreadable engine config file is skipped (not fatal);
    selection falls through to the env tier."""
    class _UnreadableCfg:
        def exists(self):
            return True

        def read_text(self):
            raise OSError("EIO: input/output error")

    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", _UnreadableCfg())
    monkeypatch.setenv("REACHY_TTS_ENGINE", "espeak")
    name, _ = tts.get_engine()
    assert name == "espeak"


def test_get_engine_dedupes_repeated_candidates(monkeypatch, tmp_path):
    """env selects piper (also the default) and piper is unavailable: the
    duplicate is skipped once and the cascade proceeds to supertonic."""
    _isolate_selection(monkeypatch, tmp_path)
    monkeypatch.setenv("REACHY_TTS_ENGINE", "piper")
    monkeypatch.setattr(tts.ENGINES["piper"], "is_available", lambda: False)
    monkeypatch.setattr(tts.ENGINES["supertonic"], "is_available", lambda: True)
    name, _ = tts.get_engine()
    assert name == "supertonic"


def test_get_engine_returns_espeak_even_if_nothing_reports_available(monkeypatch, tmp_path):
    """Last-resort contract: even when every engine (espeak included) claims
    unavailability, get_engine still hands back an espeak instance instead
    of raising — callers always get *something*."""
    _isolate_selection(monkeypatch, tmp_path)
    for eng in tts.ENGINES.values():
        monkeypatch.setattr(eng, "is_available", lambda: False)
    name, eng = tts.get_engine()
    assert name == "espeak"
    assert isinstance(eng, tts.EspeakEngine)


# ---- speak() ------------------------------------------------------------------


class _StubEngine:
    def __init__(self, wav):
        self.wav = wav
        self.calls = []

    def is_available(self):
        return True

    def synthesize_to_wav(self, text, voice=None, instructions=None):
        self.calls.append((text, voice, instructions))
        return self.wav


class _StubSink:
    def __init__(self, ok=True):
        self.ok = ok
        self.played = []

    def play_blocking(self, wav):
        self.played.append(wav)
        return self.ok


@pytest.fixture()
def stub_sink(monkeypatch):
    import reachy_subconscious_expression_app.tts.audio_sink as sink_mod
    sink = _StubSink()
    monkeypatch.setattr(sink_mod, "get_sink", lambda: sink)
    return sink


def test_speak_empty_text_returns_false(stub_sink):
    assert tts.speak("") is False
    assert stub_sink.played == []


def test_speak_success_plays_wav_through_sink(monkeypatch, tmp_path, stub_sink):
    wav = tmp_path / "ok.wav"
    wav.write_bytes(b"RIFF")
    eng = _StubEngine(wav)
    monkeypatch.setattr(tts, "get_engine", lambda override=None: ("network", eng))

    assert tts.speak("hello", voice="alloy", instructions="warmly") is True
    assert eng.calls == [("hello", "alloy", "warmly")]
    assert stub_sink.played == [wav]


def test_speak_propagates_sink_failure(monkeypatch, tmp_path, stub_sink):
    """Synthesis OK but playback failed -> speak reports False."""
    wav = tmp_path / "ok.wav"
    wav.write_bytes(b"RIFF")
    stub_sink.ok = False
    monkeypatch.setattr(tts, "get_engine", lambda override=None: ("piper", _StubEngine(wav)))
    assert tts.speak("hello") is False
    assert stub_sink.played == [wav]


def test_speak_falls_back_to_espeak_when_engine_fails(monkeypatch, tmp_path, stub_sink):
    """A non-espeak engine returning no wav triggers the documented espeak
    last-resort, and its wav is what gets played."""
    espeak_wav = tmp_path / "espeak-fallback.wav"
    espeak_wav.write_bytes(b"RIFFespeak")
    failing = _StubEngine(None)
    monkeypatch.setattr(tts, "get_engine", lambda override=None: ("piper", failing))

    fallback_calls = []

    class _FakeEspeak:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            fallback_calls.append(text)
            return espeak_wav

    monkeypatch.setattr(tts, "EspeakEngine", _FakeEspeak)
    assert tts.speak("hello world") is True
    assert fallback_calls == ["hello world"]
    assert stub_sink.played == [espeak_wav]


def test_speak_returns_false_when_all_engines_fail(monkeypatch, stub_sink):
    monkeypatch.setattr(tts, "get_engine", lambda override=None: ("piper", _StubEngine(None)))

    class _FailingEspeak:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return None

    monkeypatch.setattr(tts, "EspeakEngine", _FailingEspeak)
    assert tts.speak("hello") is False
    assert stub_sink.played == []  # nothing is sent to the sink on total failure


def test_speak_does_not_retry_espeak_with_espeak(monkeypatch, stub_sink):
    """When espeak itself was the chosen engine and it fails, speak must NOT
    instantiate a second espeak for the fallback — it just reports False."""
    monkeypatch.setattr(tts, "get_engine", lambda override=None: ("espeak", _StubEngine(None)))

    class _Bomb:
        def __init__(self):
            raise AssertionError("espeak fallback must not run when espeak already failed")

    monkeypatch.setattr(tts, "EspeakEngine", _Bomb)
    assert tts.speak("hello") is False
    assert stub_sink.played == []


# ---- current_selection() default-voice resolution ------------------------------


def _force_engine(monkeypatch, engine_id):
    monkeypatch.setattr(
        tts, "get_engine", lambda override=None: (engine_id, tts.ENGINES[engine_id])
    )
    monkeypatch.delenv("REACHY_TTS_VOICE", raising=False)
    monkeypatch.setattr(tts, "read_voice_selection", lambda: None)
    try:
        import reachy_subconscious_expression_app.identity.personas as personas
        monkeypatch.setattr(personas, "current_persona", lambda: None)
    except Exception:
        pass


def test_current_selection_defaults_piper_voice(monkeypatch):
    _force_engine(monkeypatch, "piper")
    assert tts.current_selection()["voice"] == tts.DEFAULT_PIPER_VOICE


def test_current_selection_defaults_supertonic_voice(monkeypatch):
    _force_engine(monkeypatch, "supertonic")
    assert tts.current_selection()["voice"] == tts.DEFAULT_SUPERTONIC_VOICE


def test_current_selection_blank_voice_for_espeak(monkeypatch):
    _force_engine(monkeypatch, "espeak")
    assert tts.current_selection()["voice"] == ""


def test_current_selection_env_voice_wins(monkeypatch):
    _force_engine(monkeypatch, "piper")
    monkeypatch.setenv("REACHY_TTS_VOICE", "en_GB-alan-low")
    assert tts.current_selection()["voice"] == "en_GB-alan-low"

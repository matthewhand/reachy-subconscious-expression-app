"""M93 — Voice tab structured network-TTS (M28) config panel.

Covers the full milestone contract, all offline/mocked:

  - speak-time resolver precedence (.env beats stale process env; process
    env still works when no .env entry; live re-read without restart)
  - availability flips when URL+KEY appear via the resolver
  - GET /voice pre-population from process env and from .env — and the
    guarantee that the KEY value never appears in any GET response
  - POST /voice/network/save round-trip into a tmp .env (keep/overwrite/
    clear key semantics, newline rejection)
  - POST /voice/network/test contract (engine + audio sink fully mocked)
  - is_safe_key acceptance of the whole REACHY_TTS_NETWORK_* family

The conftest autouse fixture `_isolate_credentials_env_file` points
credentials.DEFAULT_ENV_FILE at a nonexistent tmp file; tests that need
file contents re-point it themselves.
"""

from __future__ import annotations

import itertools
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.core.credentials as creds
import reachy_subconscious_expression_app.tts.engines as eng
import reachy_subconscious_expression_app.webui.server as server


SECRET = "sk-fake-test-secret-0042abcd"  # never a real key
FAMILY = (
    "REACHY_TTS_NETWORK_URL", "REACHY_TTS_NETWORK_KEY",
    "REACHY_TTS_NETWORK_MODEL", "REACHY_TTS_NETWORK_VOICE",
    "REACHY_TTS_NETWORK_INSTRUCTIONS",
)


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _enable_tts_for_voice_tests(tmp_path, monkeypatch):
    """Announcement TTS is OFF by default (WIP). These tests exercise the
    network speak path, so flip the gate on and isolate the file."""
    import reachy_subconscious_expression_app.tts.gate as tts_gate
    p = tmp_path / "tts-enabled"
    p.write_text("on")
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", p)


@pytest.fixture
def clean_family(monkeypatch):
    for k in FAMILY:
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    """A real (initially absent) .env under tmp, wired as the default."""
    p = tmp_path / ".env"
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    return p


_mtime_seq = itertools.count(1)


def _write_env(p: Path, mapping: dict[str, str]) -> None:
    creds.write_env_file(mapping, path=p)
    # Assign a strictly-increasing mtime_ns: back-to-back writes in a fast
    # test can land within one clock tick, and the resolver's cache is keyed
    # on mtime_ns. Production saves are human-paced so this is test-only.
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + next(_mtime_seq) * 1_000_000))


# ---- resolver precedence ---------------------------------------------------


def test_resolver_falls_back_to_process_env_without_env_file(clean_family, env_file, monkeypatch):
    """Dev-shell `export` still works when the .env has no entry."""
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://from-export/v1")
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_URL") == "https://from-export/v1"


def test_resolver_env_file_beats_stale_process_env(clean_family, env_file, monkeypatch):
    """UI-saved .env values win over the unit-start snapshot in os.environ."""
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://stale-snapshot/v1")
    _write_env(env_file, {"REACHY_TTS_NETWORK_URL": "https://ui-saved/v1"})
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_URL") == "https://ui-saved/v1"


def test_resolver_empty_file_entry_shadows_process_env(clean_family, env_file, monkeypatch):
    """`KEY=` in the file is an explicit live clear — it must mask the
    stale process-env snapshot, otherwise a UI clear couldn't disable the
    engine without a restart."""
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", SECRET)
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": ""})
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_KEY") == ""


def test_resolver_rereads_env_file_live(clean_family, env_file):
    """The whole point of M93: a second save applies without any restart."""
    _write_env(env_file, {"REACHY_TTS_NETWORK_VOICE": "alloy"})
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_VOICE") == "alloy"
    _write_env(env_file, {"REACHY_TTS_NETWORK_VOICE": "nova"})
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_VOICE") == "nova"


def test_resolver_returns_empty_when_unset_everywhere(clean_family, env_file):
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_URL") == ""


def test_resolver_survives_unparseable_env_file(clean_family, env_file, monkeypatch):
    """A broken .env must never take down the speak path — fall back to env."""
    env_file.write_text("whatever\n")
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://fallback/v1")

    def boom(path=None):
        raise RuntimeError("simulated parse failure")
    monkeypatch.setattr(creds, "read_env_file", boom)
    assert eng.resolve_network_env("REACHY_TTS_NETWORK_URL") == "https://fallback/v1"


# ---- availability via the resolver ----------------------------------------


def test_availability_flips_on_when_url_and_key_land_in_env_file(clean_family, env_file):
    e = eng.NetworkTTSEngine()
    assert e.is_available() is False
    _write_env(env_file, {"REACHY_TTS_NETWORK_URL": "https://x/v1"})
    assert e.is_available() is False  # URL alone is not enough
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": SECRET})
    assert e.is_available() is True


def test_availability_flips_off_when_key_cleared_in_env_file(clean_family, env_file, monkeypatch):
    """Even with a stale process-env snapshot, a UI clear disables live."""
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://stale/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", SECRET)
    e = eng.NetworkTTSEngine()
    assert e.is_available() is True
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": ""})
    assert e.is_available() is False


def test_synthesize_uses_env_file_values_at_speak_time(clean_family, env_file, monkeypatch, tmp_path):
    """The HTTP call (mocked) must carry the freshly-saved .env values,
    not the stale process env — the no-restart guarantee end to end."""
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://stale/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "sk-stale-snapshot-key")
    _write_env(env_file, {
        "REACHY_TTS_NETWORK_URL": "https://fresh.example/v1",
        "REACHY_TTS_NETWORK_KEY": SECRET,
        "REACHY_TTS_NETWORK_MODEL": "gpt-4o-mini-tts",
        "REACHY_TTS_NETWORK_VOICE": "nova",
    })
    monkeypatch.setattr(eng, "_out_dir", lambda: tmp_path)

    captured = {}

    class _OK:
        content = b"RIFFFAKE"
        def raise_for_status(self):
            pass

    import httpx
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **kw: (captured.update(kw, url=url), _OK())[1])

    out = eng.NetworkTTSEngine().synthesize_to_wav("hello")
    assert out is not None
    assert captured["url"] == "https://fresh.example/v1/audio/speech"
    assert captured["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert captured["json"]["model"] == "gpt-4o-mini-tts"
    assert captured["json"]["voice"] == "nova"


def test_resolve_instructions_global_tier_reads_env_file_live(clean_family, env_file):
    _write_env(env_file, {"REACHY_TTS_NETWORK_INSTRUCTIONS": "speak like a pirate"})
    assert eng.resolve_instructions(None, None) == "speak like a pirate"


# ---- network_status() -------------------------------------------------------


def test_network_status_masks_key_to_last4(clean_family, env_file):
    _write_env(env_file, {
        "REACHY_TTS_NETWORK_URL": "https://x/v1",
        "REACHY_TTS_NETWORK_KEY": SECRET,
    })
    s = eng.network_status()
    assert s["available"] is True
    assert s["key_set"] is True
    assert s["key_length"] == len(SECRET)
    assert s["key_last4"] == SECRET[-4:]
    assert SECRET not in repr(s)


def test_network_status_hides_last4_for_short_keys(clean_family, env_file):
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": "tiny"})
    s = eng.network_status()
    assert s["key_set"] is True
    assert s["key_last4"] == ""  # last-4 of a 4-char key would be the whole secret


def test_is_safe_key_accepts_whole_network_family():
    assert all(creds.is_safe_key(k) for k in FAMILY)
    assert set(FAMILY) == set(eng.NETWORK_ENV_KEYS)


# ---- GET /voice — pre-population + no key leakage ---------------------------


def test_voice_tab_prepopulates_from_env_file(client, clean_family, env_file):
    _write_env(env_file, {
        "REACHY_TTS_NETWORK_URL": "https://prefill.example/v1",
        "REACHY_TTS_NETWORK_MODEL": "tts-1-hd",
        "REACHY_TTS_NETWORK_VOICE": "shimmer",
        "REACHY_TTS_NETWORK_INSTRUCTIONS": "speak gently",
        "REACHY_TTS_NETWORK_KEY": SECRET,
    })
    r = client.get("/voice")
    assert r.status_code == 200
    assert 'value="https://prefill.example/v1"' in r.text
    assert 'value="tts-1-hd"' in r.text
    assert 'value="shimmer"' in r.text
    assert 'value="speak gently"' in r.text
    assert 'data-testid="network-tts-available"' in r.text


def test_voice_tab_prepopulates_from_process_env(client, clean_family, env_file, monkeypatch):
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://from-env/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "tts-1")
    r = client.get("/voice")
    assert r.status_code == 200
    assert 'value="https://from-env/v1"' in r.text
    assert 'value="tts-1"' in r.text


def test_voice_tab_never_leaks_key_value_via_get(client, clean_family, env_file, monkeypatch):
    """The masked-key contract: set/unset + last-4 only, never the secret —
    whether the key lives in the .env or in the process env."""
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": SECRET})
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", SECRET)
    r = client.get("/voice")
    assert r.status_code == 200
    assert SECRET not in r.text
    assert SECRET[:-4] not in r.text
    assert SECRET[-4:] in r.text          # the rotation hint IS shown
    # the password input itself stays empty
    assert 'name="key" id="net-key" value=""' in r.text


def test_voice_tab_unconfigured_shows_not_set(client, clean_family, env_file):
    r = client.get("/voice")
    assert r.status_code == 200
    assert "key not set" in r.text
    assert 'data-testid="network-tts-unavailable"' in r.text


# ---- POST /voice/network/save -----------------------------------------------


def test_save_round_trips_to_env_file_and_reports_available(client, clean_family, env_file):
    r = client.post("/voice/network/save", json={
        "url": "https://saved.example/v1", "model": "tts-1-hd",
        "voice": "onyx", "instructions": "speak warmly", "key": SECRET,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["available"] is True
    assert body["key_set"] is True
    assert body["key_last4"] == SECRET[-4:]
    stored = creds.read_env_file(env_file)
    assert stored["REACHY_TTS_NETWORK_URL"] == "https://saved.example/v1"
    assert stored["REACHY_TTS_NETWORK_MODEL"] == "tts-1-hd"
    assert stored["REACHY_TTS_NETWORK_VOICE"] == "onyx"
    assert stored["REACHY_TTS_NETWORK_INSTRUCTIONS"] == "speak warmly"
    assert stored["REACHY_TTS_NETWORK_KEY"] == SECRET
    # secret never echoed back in the response
    assert SECRET not in r.text


def test_save_blank_key_keeps_stored_secret(client, clean_family, env_file):
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": SECRET})
    r = client.post("/voice/network/save", json={
        "url": "https://new-url/v1", "key": "",
    })
    assert r.json()["ok"] is True
    stored = creds.read_env_file(env_file)
    assert stored["REACHY_TTS_NETWORK_KEY"] == SECRET   # untouched
    assert stored["REACHY_TTS_NETWORK_URL"] == "https://new-url/v1"


def test_save_clear_key_flag_clears_and_flips_availability(client, clean_family, env_file, monkeypatch):
    # stale snapshot says configured; the UI clear must win live
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", SECRET)
    _write_env(env_file, {"REACHY_TTS_NETWORK_KEY": SECRET})
    r = client.post("/voice/network/save", json={
        "url": "https://x/v1", "key": "", "clear_key": True,
    })
    body = r.json()
    assert body["ok"] is True
    assert body["key_set"] is False
    assert body["available"] is False
    assert creds.read_env_file(env_file)["REACHY_TTS_NETWORK_KEY"] == ""


def test_save_then_engine_availability_flips_without_restart(client, clean_family, env_file):
    e = eng.NetworkTTSEngine()
    assert e.is_available() is False
    client.post("/voice/network/save", json={
        "url": "https://live.example/v1", "key": SECRET,
    })
    assert e.is_available() is True     # same process, no restart


def test_save_rejects_newline_value_with_400(client, clean_family, env_file):
    r = client.post("/voice/network/save", json={
        "url": "https://x/v1", "key": "bad\nkey",
    })
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert not env_file.exists() or "bad" not in env_file.read_text()


def test_save_preserves_unrelated_env_lines(client, clean_family, env_file):
    env_file.write_text('# comment\nHF_TOKEN="keepme"\n')
    client.post("/voice/network/save", json={
        "url": "https://x/v1", "key": SECRET,
    })
    text = env_file.read_text()
    assert "# comment" in text
    assert 'HF_TOKEN="keepme"' in text


# ---- POST /voice/network/test ------------------------------------------------


class _FakeNetworkEngine:
    engine_id = "network"

    def __init__(self, available=True, wav=None):
        self._available = available
        self._wav = wav
        self.calls = []

    def is_available(self):
        return self._available

    def synthesize_to_wav(self, text, voice=None, instructions=None):
        self.calls.append(text)
        return self._wav


def test_network_test_400_when_tts_gate_off(client, clean_family, env_file, monkeypatch, tmp_path):
    import reachy_subconscious_expression_app.tts.gate as tts_gate
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-off-missing")
    r = client.post("/voice/network/test", json={})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert "WIP" in r.json()["error"]


def test_network_test_400_when_not_configured(client, clean_family, env_file, monkeypatch):
    monkeypatch.setitem(eng.ENGINES, "network", _FakeNetworkEngine(available=False))
    r = client.post("/voice/network/test", json={})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert "not configured" in r.json()["error"]


def test_network_test_502_when_synthesis_fails(client, clean_family, env_file, monkeypatch):
    monkeypatch.setitem(eng.ENGINES, "network", _FakeNetworkEngine(available=True, wav=None))
    r = client.post("/voice/network/test", json={})
    assert r.status_code == 502
    assert r.json()["ok"] is False


def test_network_test_speaks_through_sink_no_fallback(client, clean_family, env_file, monkeypatch, tmp_path):
    """Happy path: synthesizes via the network engine ONLY and plays through
    the audio sink — and never falls back to espeak (a truthful config test)."""
    wav = tmp_path / "out.wav"
    wav.write_bytes(b"RIFFFAKE")
    fake = _FakeNetworkEngine(available=True, wav=wav)
    monkeypatch.setitem(eng.ENGINES, "network", fake)

    played = []

    class _FakeSink:
        def play_blocking(self, path):
            played.append(path)
            return True

    from reachy_subconscious_expression_app.tts import audio_sink
    monkeypatch.setattr(audio_sink, "get_sink", lambda: _FakeSink())

    espeak_called = []
    monkeypatch.setattr(eng.EspeakEngine, "synthesize_to_wav",
                        lambda self, *a, **kw: espeak_called.append(a) or None)

    r = client.post("/voice/network/test", json={"text": "config check"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "engine_id": "network"}
    assert fake.calls == ["config check"]
    assert played == [wav]
    assert espeak_called == []


# ---- auth tiers (M49.6 enforce mode) -----------------------------------------


@pytest.fixture
def enforce_auth(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token-test")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "adm-token-test")


@pytest.fixture
def lan_client():
    """LAN-shaped client IP so the loopback bypass doesn't short-circuit auth."""
    return TestClient(server.app, client=("192.0.2.5", 12345))


def test_network_save_requires_admin_tier(enforce_auth, lan_client, clean_family, env_file):
    """Writes REACHY_TTS_NETWORK_KEY → must match the /credentials/set tier."""
    payload = {"url": "https://x/v1", "key": SECRET}
    r = lan_client.post("/voice/network/save", json=payload)
    assert r.status_code == 401
    r = lan_client.post("/voice/network/save", json=payload,
                        headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 401          # family is NOT enough for secret writes
    r = lan_client.post("/voice/network/save", json=payload,
                        headers={"Authorization": "Bearer adm-token-test"})
    assert r.status_code == 200


def test_network_test_is_family_tier(enforce_auth, lan_client, clean_family, env_file, monkeypatch):
    """Test-speak matches /voice/preview: family can poke it, anon cannot."""
    monkeypatch.setitem(eng.ENGINES, "network", _FakeNetworkEngine(available=False))
    r = lan_client.post("/voice/network/test", json={})
    assert r.status_code == 401
    r = lan_client.post("/voice/network/test", json={},
                        headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 400          # authed; engine just isn't configured

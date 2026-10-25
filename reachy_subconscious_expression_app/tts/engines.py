"""TTS engines — espeak / piper / supertonic / network.

All implement the same `TTSEngine` Protocol:
    synthesize_to_wav(text) -> Path
    is_available() -> bool

The top-level `speak(text)` picks the configured engine, synthesizes to a
wav in /dev/shm (or /tmp), and plays via `aplay -D plug:reachymini_audio_sink`.
No ReachyMini context required → motor-lock-safe.

Engine selection precedence:
  1. `engine_override` argument to speak()
  2. file `/tmp/reachy-tts-engine.txt` (written by the WebUI)
  3. env `REACHY_TTS_ENGINE`
  4. DEFAULT_ENGINE (piper)
  5. fall back to next available engine if chosen one fails on first synth
     (auto-cascade: piper → supertonic → espeak)
  6. ultimate fallback: espeak (always available; documented as error-fallback)
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Protocol

log = logging.getLogger("tts")


DEFAULT_ENGINE = "piper"
DEFAULT_PIPER_VOICE = "en_US-lessac-low"
DEFAULT_SUPERTONIC_VOICE = "M1"

AUDIO_DEVICE = os.environ.get("REACHY_TTS_AUDIO_SINK", "plug:reachymini_audio_sink")

# Picks /dev/shm if available (RAM-backed; cleaner) else /tmp.
def _out_dir() -> Path:
    for candidate in ("/dev/shm/reachy_tts", "/tmp/reachy_tts"):
        try:
            Path(candidate).mkdir(parents=True, exist_ok=True)
            return Path(candidate)
        except Exception:
            continue
    return Path(tempfile.gettempdir())


def _checksum(text: str, extra: str = "") -> str:
    return hashlib.sha256((text + "|" + extra).encode()).hexdigest()[:16]


def _prepare_tts_text(text: str) -> str:
    """Single choke: every engine synth sees sanitised speech text."""
    from .speech_text import prepare_speech_text
    return prepare_speech_text(text)


# ---------- bounded WAV cache (M24 bug10) ---------------------------------
#
# Every engine writes its synthesized WAV into _out_dir() (/dev/shm/reachy_tts
# on RAM tmpfs, else /tmp/reachy_tts), keyed by a checksum of (text|voice).
# A new unique utterance always writes a new file and the only reuse is the
# `if out.exists(): return out` short-circuit — so on the continuously-speaking
# subconscious the directory grows unbounded, a slow RAM leak on the disk-tight
# Pi. _enforce_cache_budget() runs after each successful write and evicts the
# OLDEST files (by mtime) once the cache exceeds a size and/or count cap.
#
# Caps (env-tunable; <=0 disables that dimension):
#   REACHY_TTS_CACHE_MAX_MB    total size budget across *.wav  (default 32)
#   REACHY_TTS_CACHE_MAX_FILES max number of *.wav             (default 256)
#
# Safety contract: the file just written (`keep`) is NEVER evicted, even if it
# alone exceeds the budget; all stat/unlink calls tolerate ENOENT and races so
# a concurrent synth/cleanup can never raise out of the hot speak() path.

DEFAULT_CACHE_MAX_MB = 32
DEFAULT_CACHE_MAX_FILES = 256


def _cache_cap(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name)
    if raw is None or raw == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        log.warning("%s=%r is not a number; using default %d", env_name, raw, default)
        return default


def _enforce_cache_budget(keep: Path | None = None) -> None:
    """Evict oldest *.wav from the TTS cache dir to stay under the budget.

    Called after each successful synth-to-disk. `keep` is the file just written
    and is guaranteed to survive regardless of the cap. Best-effort: any error
    (the cache dir vanished, a file unlinked concurrently, a permission hiccup)
    is swallowed so this can never break synthesis.
    """
    max_mb = _cache_cap("REACHY_TTS_CACHE_MAX_MB", DEFAULT_CACHE_MAX_MB)
    max_files = _cache_cap("REACHY_TTS_CACHE_MAX_FILES", DEFAULT_CACHE_MAX_FILES)
    max_bytes = max_mb * 1024 * 1024 if max_mb > 0 else 0
    if max_bytes <= 0 and max_files <= 0:
        return  # both dimensions disabled — nothing to enforce

    try:
        cache_dir = _out_dir()
        keep_resolved: Path | None = None
        if keep is not None:
            try:
                keep_resolved = keep.resolve()
            except Exception:
                keep_resolved = keep

        # Snapshot (mtime, size, path) once; tolerate files vanishing mid-scan.
        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        total_count = 0
        for p in cache_dir.glob("*.wav"):
            try:
                st = p.stat()
            except OSError:
                continue  # vanished between glob and stat — skip
            entries.append((st.st_mtime, st.st_size, p))
            total_bytes += st.st_size
            total_count += 1

        def _over() -> bool:
            return (max_bytes > 0 and total_bytes > max_bytes) or (
                max_files > 0 and total_count > max_files
            )

        if not _over():
            return

        # Oldest first.
        entries.sort(key=lambda e: e[0])
        for _mtime, size, p in entries:
            if not _over():
                break
            # NEVER evict the file we just wrote.
            if keep_resolved is not None:
                try:
                    same = p.resolve() == keep_resolved
                except Exception:
                    same = p == keep
                if same:
                    continue
            try:
                p.unlink()
            except FileNotFoundError:
                pass  # already gone — still counts as freed
            except OSError as e:
                log.debug("tts cache evict skip %s: %s", p, e)
                continue
            total_bytes -= size
            total_count -= 1
    except Exception:
        # The cache policy is strictly best-effort; never let it bubble up.
        log.debug("tts cache budget enforcement skipped", exc_info=True)


# M51 — operator's TTS engine choice persists across Pi reboots now.
# Env override REACHY_TTS_ENGINE_FILE still wins (for tests and the rare
# advanced operator who wants to redirect this file).
from ..core.state_paths import persistent_path as _persistent_path  # noqa: E402

ENGINE_CONFIG_FILE = _persistent_path("REACHY_TTS_ENGINE_FILE", "tts-engine.txt")
# Optional operator override for announcement voice id (piper-style usually).
VOICE_CONFIG_FILE = _persistent_path("REACHY_TTS_VOICE_FILE", "tts-voice.txt")


def _looks_like_piper_voice_id(voice: str) -> bool:
    """Heuristic: rhasspy piper ids are LOCALE-name-style (two+ hyphens)."""
    v = (voice or "").strip()
    if not v or v.count("-") < 2:
        return False
    if v in SUPERTONIC_VOICES:
        return False
    # Common OpenAI-style short names are single tokens.
    if v.lower() in ("alloy", "echo", "fable", "onyx", "nova", "shimmer"):
        return False
    return True


def read_voice_selection() -> str | None:
    """Operator file override for announce voice (empty/missing → None)."""
    try:
        if not VOICE_CONFIG_FILE.exists():
            return None
        raw = VOICE_CONFIG_FILE.read_text(encoding="utf-8").strip().split("\n", 1)[0].strip()
        return raw or None
    except Exception:
        return None


def set_voice_selection(voice_id: str) -> None:
    """Persist announcement voice id (atomic). Does not touch the TTS gate."""
    VOICE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = VOICE_CONFIG_FILE.with_suffix(VOICE_CONFIG_FILE.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(str(voice_id).strip() + "\n")
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, VOICE_CONFIG_FILE)


def network_configured() -> bool:
    """True when network TTS has URL+key (may still fail at synth time)."""
    try:
        return bool(NetworkTTSEngine().is_available())
    except Exception:
        return False


def resolve_announce_voice(
    *,
    engine_id: str,
    explicit: str | None = None,
) -> str | None:
    """Resolve announcement voice for *engine_id* honestly across id namespaces.

    Precedence:
      1. non-empty *explicit* (unless engine=network and it looks like a piper id)
      2. REACHY_TTS_VOICE env
      3. VOICE_CONFIG_FILE
      4. engine-specific defaults / persona map

    Persona.voice is a **piper** id. It is **never** passed to network TTS.
    """
    eng = (engine_id or "").strip().lower()
    exp = (explicit or "").strip() or None

    if eng == "network":
        # Wrong namespace: greet paths often pass persona.voice (piper id).
        if exp and _looks_like_piper_voice_id(exp):
            log.info(
                "announce voice %r ignored for network (piper-style id); using network voice",
                exp,
            )
            exp = None
        if exp:
            return exp
        env_v = (os.environ.get("REACHY_TTS_VOICE") or "").strip()
        if env_v and not _looks_like_piper_voice_id(env_v):
            return env_v
        file_v = read_voice_selection()
        if file_v and not _looks_like_piper_voice_id(file_v):
            return file_v
        try:
            nv = resolve_network_env(NETWORK_VOICE_ENV)
            if nv:
                return nv
        except Exception:
            pass
        return "alloy"

    if exp:
        return exp
    env_v = (os.environ.get("REACHY_TTS_VOICE") or "").strip()
    if env_v:
        return env_v
    file_v = read_voice_selection()
    if file_v:
        return file_v

    if eng == "piper":
        try:
            from ..identity.personas import current_persona
            p = current_persona()
            if p is not None and getattr(p, "voice", None):
                return str(p.voice)
        except Exception:
            pass
        return DEFAULT_PIPER_VOICE

    if eng == "supertonic":
        # Persona.voice is piper-shaped; only use if it is a known style id.
        try:
            from ..identity.personas import current_persona
            p = current_persona()
            pv = str(getattr(p, "voice", "") or "")
            if pv in SUPERTONIC_VOICES:
                return pv
        except Exception:
            pass
        return DEFAULT_SUPERTONIC_VOICE

    # espeak / unknown — no voice id
    return None


# ---------- Protocol ------------------------------------------------------

class TTSEngine(Protocol):
    engine_id: str

    def is_available(self) -> bool: ...
    def synthesize_to_wav(self, text: str, voice: str | None = None,
                          instructions: str | None = None) -> Path | None: ...


# ---------- espeak (error fallback) ---------------------------------------

class EspeakEngine:
    engine_id = "espeak"

    def is_available(self) -> bool:
        from shutil import which
        return which("espeak") is not None

    def synthesize_to_wav(self, text: str, voice: str | None = None,
                          instructions: str | None = None) -> Path | None:
        text = _prepare_tts_text(text)
        if not text:
            return None
        out = _out_dir() / f"espeak-{_checksum(text, voice or '')}.wav"
        if out.exists():
            return out
        try:
            rc = subprocess.run(
                ["espeak", "-s", "160", "-w", str(out), "--", text],  # -- : text may start with "-"
                capture_output=True, text=True, timeout=15,
            )
        except Exception:
            log.exception("espeak failed")
            return None
        if rc.returncode != 0:
            log.warning("espeak rc=%d: %s", rc.returncode, rc.stderr[:200])
            return None
        _enforce_cache_budget(out)
        return out


# ---------- piper (neural) ------------------------------------------------

class PiperEngine:
    engine_id = "piper"
    _voice_cache: dict = {}  # voice_id -> PiperVoice instance

    def is_available(self) -> bool:
        try:
            import piper  # noqa
            return True
        except ImportError:
            return False

    def _load_voice(self, voice_id: str):
        if voice_id in self._voice_cache:
            return self._voice_cache[voice_id]
        try:
            from piper import PiperVoice
            from huggingface_hub import hf_hub_download
        except ImportError:
            return None
        parts = voice_id.split("-")
        if len(parts) != 3:
            log.warning("piper voice id %r must be LOCALE-NAME-STYLE", voice_id)
            return None
        locale, name, style = parts
        short_lang = locale.split("_")[0] if "_" in locale else locale[:2].lower()
        onnx_path = f"{short_lang}/{locale}/{name}/{style}/{voice_id}.onnx"
        json_path = f"{short_lang}/{locale}/{name}/{style}/{voice_id}.onnx.json"
        # Outside cloud scope use only the cached voice (no Hugging Face call).
        local_only = False
        try:
            from ..core.processing_scope import allows
            local_only = not allows("tts", "cloud")
        except Exception:
            local_only = False
        hf_kw = {"local_files_only": True} if local_only else {}
        try:
            onnx = hf_hub_download(repo_id="rhasspy/piper-voices", filename=onnx_path, **hf_kw)
            cfg = hf_hub_download(repo_id="rhasspy/piper-voices", filename=json_path, **hf_kw)
            voice = PiperVoice.load(onnx, config_path=cfg)
            self._voice_cache[voice_id] = voice
            return voice
        except Exception as e:
            log.warning("piper voice load failed for %r: %s", voice_id, e)
            return None

    def synthesize_to_wav(self, text: str, voice: str | None = None,
                          instructions: str | None = None) -> Path | None:
        text = _prepare_tts_text(text)
        if not text:
            return None
        vid = voice or DEFAULT_PIPER_VOICE
        v = self._load_voice(vid)
        if v is None:
            return None
        out = _out_dir() / f"piper-{vid}-{_checksum(text, vid)}.wav"
        if out.exists():
            return out
        try:
            import wave
            with wave.open(str(out), "wb") as wf:
                v.synthesize_wav(text, wf)
        except Exception:
            log.exception("piper synthesize failed")
            return None
        if not out.exists() or out.stat().st_size == 0:
            return None
        _enforce_cache_budget(out)
        return out


# ---------- supertonic (neural) -------------------------------------------

class SupertonicEngine:
    engine_id = "supertonic"
    _tts = None  # lazy-loaded singleton

    def is_available(self) -> bool:
        try:
            import supertonic  # noqa
            return True
        except ImportError:
            return False

    def _load(self):
        if self._tts is not None:
            return self._tts
        try:
            from supertonic import TTS
            self._tts = TTS(auto_download=True)
            return self._tts
        except Exception as e:
            log.warning("supertonic load failed: %s", e)
            return None

    def synthesize_to_wav(self, text: str, voice: str | None = None,
                          instructions: str | None = None) -> Path | None:
        text = _prepare_tts_text(text)
        if not text:
            return None
        vname = voice or DEFAULT_SUPERTONIC_VOICE
        tts = self._load()
        if tts is None:
            return None
        out = _out_dir() / f"supertonic-{vname}-{_checksum(text, vname)}.wav"
        if out.exists():
            return out
        try:
            style = tts.get_voice_style(voice_name=vname)
            wav, _dur = tts.synthesize(text, voice_style=style, total_steps=5, speed=1.1)
            tts.save_audio(wav, str(out))
        except Exception:
            log.exception("supertonic synthesize failed")
            return None
        if not out.exists() or out.stat().st_size == 0:
            return None
        _enforce_cache_budget(out)
        return out


# ---------- network (M28) — OpenAI-compatible /v1/audio/speech ------------

NETWORK_URL_ENV = "REACHY_TTS_NETWORK_URL"        # base URL e.g. https://api.openai.com/v1
NETWORK_KEY_ENV = "REACHY_TTS_NETWORK_KEY"
NETWORK_MODEL_ENV = "REACHY_TTS_NETWORK_MODEL"    # default 'breeze' (tts.network_config)
NETWORK_VOICE_ENV = "REACHY_TTS_NETWORK_VOICE"    # default 'alloy'
NETWORK_INSTRUCTIONS_ENV = "REACHY_TTS_NETWORK_INSTRUCTIONS"  # optional stage-direction

# The full key family, in the order the M93 Voice-tab panel renders them.
NETWORK_ENV_KEYS = (
    NETWORK_URL_ENV, NETWORK_KEY_ENV, NETWORK_MODEL_ENV,
    NETWORK_VOICE_ENV, NETWORK_INSTRUCTIONS_ENV,
)


# ---------- M93: speak-time env resolution for REACHY_TTS_NETWORK_* -------
#
# Why not plain os.environ: the systemd units snapshot ~/reachy-boot/.env
# into the process environment ONCE at unit start (EnvironmentFile=). The
# M93 Voice-tab panel writes new values into that file while the services
# keep running, so an os.environ lookup would keep serving the stale
# unit-start snapshot until the next restart — and the whole point of the
# panel is "save, then click test-speak" with no restart.
#
# Resolution precedence, highest first:
#
#   1. ~/reachy-boot/.env — re-read fresh on every call (with an mtime_ns
#      cache so the hot path is a single stat()). A key PRESENT in the file
#      wins even when its value is empty: writing `KEY=` via the UI is an
#      explicit live clear and must shadow the stale process-env snapshot.
#      (Removing the line entirely — e.g. Credentials-tab "Clear" — lets
#      tier 2 resurface until the next restart; documented trade-off.)
#   2. process env — covers the dev-shell `export REACHY_TTS_NETWORK_URL=…`
#      case when the .env has no entry for that key at all, and any
#      environment where no .env exists.
#
# The .env is tiny (well under a KB), so even a full re-parse per speak()
# would be fine; the cache just makes is_available() — called by the
# failover chain on every utterance and by the WebUI engine table — ~free.

_boot_env_cache: tuple[Path, int, dict[str, str]] | None = None  # (path, mtime_ns, parsed)


def _boot_env() -> dict[str, str]:
    """Parsed ~/reachy-boot/.env (or {} if absent/unreadable), mtime-cached.

    Resolves ``credentials.DEFAULT_ENV_FILE`` per call (not at import) so
    test fixtures that monkeypatch the constant are honoured."""
    global _boot_env_cache
    from ..core import credentials
    path = credentials.DEFAULT_ENV_FILE
    try:
        st = path.stat()
    except OSError:
        _boot_env_cache = None
        return {}
    cached = _boot_env_cache
    if cached is not None and cached[0] == path and cached[1] == st.st_mtime_ns:
        return cached[2]
    try:
        parsed = credentials.read_env_file(path)
    except Exception:
        # Never let a half-written/unreadable .env break the speak path —
        # fall back to the process-env tier.
        log.warning("could not parse %s; using process env only", path, exc_info=True)
        _boot_env_cache = None
        return {}
    _boot_env_cache = (path, st.st_mtime_ns, parsed)
    return parsed


def resolve_network_env(name: str) -> str:
    """Effective value for one REACHY_TTS_NETWORK_* key.

    Precedence: fresh .env read (UI-saved values, applies without restart)
    > process env (unit-start snapshot / dev-shell export). See the block
    comment above for the full rationale. Returns "" when unset anywhere."""
    env = _boot_env()
    if name in env:
        return env[name]
    return os.environ.get(name, "")


def network_status() -> dict:
    """For the WebUI Voice tab (M93): effective network-TTS config.

    SECURITY: the KEY value itself is NEVER included — only set/length and,
    for keys long enough that it can't reconstruct a meaningful fraction of
    the secret (>= 8 chars), the last 4 characters as a rotation hint."""
    key = resolve_network_env(NETWORK_KEY_ENV)
    return {
        "url": resolve_network_env(NETWORK_URL_ENV),
        "model": resolve_network_env(NETWORK_MODEL_ENV),
        "voice": resolve_network_env(NETWORK_VOICE_ENV),
        "instructions": resolve_network_env(NETWORK_INSTRUCTIONS_ENV),
        "key_set": bool(key),
        "key_length": len(key),
        "key_last4": key[-4:] if len(key) >= 8 else "",
        "available": NetworkTTSEngine().is_available(),
    }


class NetworkTTSEngine:
    """Off-device TTS via an OpenAI-compatible /v1/audio/speech endpoint.

    Reads URL + key + model via the M93 speak-time resolver (fresh
    ~/reachy-boot/.env beats the stale process-env snapshot — see
    resolve_network_env above). Available only when both URL + key are
    set; otherwise reports is_available()=False so the failover chain
    picks the next engine (piper → espeak).

    The optional `instructions` parameter (a stage-direction like
    "speak with calm warmth, slightly amused") is sent to the upstream
    if set; many OpenAI-compat servers honor it. Older servers ignore it.
    """

    engine_id = "network"

    def is_available(self) -> bool:
        # Via the M93 resolver (not os.environ): a Voice-tab save of URL+KEY
        # must flip availability live so the failover chain re-evaluates
        # without a service restart.
        try:
            from ..core.processing_scope import current, tts_targets
            if current() == "device":
                return False
            if tts_targets():
                return True
        except Exception:
            pass
        url = resolve_network_env(NETWORK_URL_ENV)
        if not url:
            return False
        # processing_scope: device never calls network TTS; lan only a LAN URL.
        try:
            from ..core.processing_scope import allows_url
            if not allows_url("tts", str(url)):
                return False
        except Exception:
            pass
        return True

    def synthesize_to_wav(self, text: str, voice: str | None = None,
                          instructions: str | None = None) -> Path | None:
        text = _prepare_tts_text(text)
        if not text:
            return None
        if not self.is_available():
            return None
        # Speak-time resolution (M93): fresh .env beats the stale unit-start
        # process-env snapshot; see resolve_network_env for the precedence.
        from .network_config import normalize_tts_model, speech_url
        try:
            from ..core.processing_scope import key_for_url, tts_targets
            scoped = tts_targets()
        except Exception:
            scoped = []
        if scoped:
            t = scoped[0]
            url = t.url
            key = key_for_url(url, resolve_network_env(NETWORK_KEY_ENV))
            model = t.model
        else:
            url = speech_url(resolve_network_env(NETWORK_URL_ENV))
            key = resolve_network_env(NETWORK_KEY_ENV)
            model = resolve_network_env(NETWORK_MODEL_ENV) or ""
        if not model:
            model = os.environ.get("LOCAL_TTS_MODEL") or ""
        if not model:
            try:
                from ..core.provider_mode import persisted_tts_model_hint
                model = persisted_tts_model_hint() or ""
            except Exception:
                model = ""
        model = normalize_tts_model(model)
        scoped_voice = scoped[0].voice if scoped else ""
        chosen_voice = voice or scoped_voice or resolve_network_env(NETWORK_VOICE_ENV) or "alloy"
        instructions = instructions or resolve_network_env(NETWORK_INSTRUCTIONS_ENV) or None
        if not instructions:
            try:
                from ..core.provider_mode import persisted_tts_instructions
                instructions = persisted_tts_instructions()
            except Exception:
                instructions = None

        cache_key = _checksum(text, f"{model}|{chosen_voice}|{instructions or ''}")
        out = _out_dir() / f"network-{cache_key}.wav"
        if out.exists():
            return out

        try:
            import httpx
        except Exception as e:
            log.warning("httpx not importable, network TTS disabled: %s", e)
            return None

        from .network_config import network_seed
        payload: dict = {
            "model": model,
            "voice": chosen_voice,
            "input": text,
            "response_format": "wav",
            "seed": network_seed(),
        }
        if instructions:
            payload["instructions"] = instructions
        try:
            _headers = {"Content-Type": "application/json"}
            if key:
                _headers["Authorization"] = f"Bearer {key}"
            t0 = time.time()
            r = httpx.post(
                url,
                headers=_headers,
                json=payload,
                timeout=20.0,
            )
            r.raise_for_status()
            try:
                from ..core.service_tracker import ServiceTracker
                ServiceTracker.get().record_attempt(
                    "network_tts", True,
                    latency_ms=int((time.time() - t0) * 1000),
                    http_code=r.status_code
                )
            except Exception:
                pass
        except Exception as e:
            log.warning("network TTS request failed: %s", e)
            return None

        try:
            out.write_bytes(r.content)
        except Exception:
            log.exception("network TTS: failed to write wav to %s", out)
            return None
        # Validate it's real audio: an OpenAI-compatible / proxy server can
        # return 200 with an EMPTY body or a JSON/HTML error page (which
        # raise_for_status won't catch). Without this we'd cache the garbage,
        # serve it forever, and never fall through to the espeak floor. Mirror
        # the on-device engines' empty-output guard.
        try:
            ctype = ((getattr(r, "headers", None) or {}).get(
                "content-type") or "").lower()
            if (out.stat().st_size == 0
                    or "json" in ctype or "html" in ctype or "text" in ctype):
                log.warning("network TTS: non-audio/empty response "
                            "(%d bytes, content-type=%r) — discarding",
                            out.stat().st_size, ctype)
                out.unlink(missing_ok=True)
                return None
        except Exception:
            out.unlink(missing_ok=True)
            return None
        _enforce_cache_budget(out)
        return out


# ---------- per-utterance stage-directions (M28 extension) ----------------

# Keyed off MotionDesire.prosody — the conscious LLM already colours every
# desire with one of these five values, so they make a natural default
# stage-direction when the caller didn't pin an explicit one. Only the
# network engine consumes instructions; on-device engines ignore them.
PROSODY_INSTRUCTIONS: dict[str, str] = {
    "calm": "Speak calmly and evenly, relaxed and unhurried.",
    "energetic": "Speak with bright, lively energy and a quick pace.",
    "terse": "Speak briskly and matter-of-factly, no embellishment.",
    "warm": "Speak with gentle warmth and friendliness.",
    "serious": "Speak in a measured, serious, focused tone.",
}

PROSODY_INSTRUCTIONS_ENV = "REACHY_TTS_PROSODY_INSTRUCTIONS"  # "0" disables


def resolve_instructions(explicit: str | None, prosody: str | None) -> str | None:
    """Resolve the effective TTS stage-direction for one utterance.

    Precedence: explicit per-desire value > operator's global
    ``REACHY_TTS_NETWORK_INSTRUCTIONS`` env > prosody-derived default
    (disable the last tier with ``REACHY_TTS_PROSODY_INSTRUCTIONS=0``).
    Returns None when nothing applies — the engine then sends no
    ``instructions`` field at all, exactly the pre-M28-extension shape.
    """
    if explicit and explicit.strip():
        return explicit.strip()
    # M93: resolver, not os.environ — a Voice-tab edit of the global
    # stage-direction applies to the next utterance without a restart.
    env_global = resolve_network_env(NETWORK_INSTRUCTIONS_ENV)
    if env_global:
        return env_global
    # Issue #11: persisted upgrade instructions (non-secret companion field).
    try:
        from ..core.provider_mode import persisted_tts_instructions
        persisted = persisted_tts_instructions()
        if persisted:
            return persisted
    except Exception:
        pass
    if os.environ.get(PROSODY_INSTRUCTIONS_ENV, "1") != "0" and prosody:
        return PROSODY_INSTRUCTIONS.get(prosody)
    return None


# ---------- registry ------------------------------------------------------

ENGINES: dict[str, TTSEngine] = {
    "network": NetworkTTSEngine(),
    "piper": PiperEngine(),
    "supertonic": SupertonicEngine(),
    "espeak": EspeakEngine(),  # last so it's tried as fallback last
}

# Curated short-list of voices the WebUI offers. Full piper catalog is huge;
# we ship a handful with different voices/genders/styles. User can paste any
# valid LOCALE-NAME-STYLE id manually if they want more.
PIPER_VOICES = [
    "en_US-lessac-low",      # default; clean female-ish
    "en_US-lessac-medium",   # higher fidelity
    "en_US-ryan-low",        # male
    "en_US-ryan-medium",     # male
    "en_US-amy-low",         # female
    "en_US-amy-medium",      # female
    "en_GB-alan-low",        # British male
    "en_GB-jenny_dioco-medium",  # British female
]
SUPERTONIC_VOICES = ["M1", "M2", "F1", "F2"]  # supertonic exposes voice styles
ESPEAK_VOICES: list[str] = []  # not configurable in our wrapper


def list_voices(engine_id: str) -> list[str]:
    if engine_id == "piper":
        return list(PIPER_VOICES)
    if engine_id == "supertonic":
        return list(SUPERTONIC_VOICES)
    return []


# ---------- engine selection ----------------------------------------------

def get_engine(engine_override: str | None = None) -> tuple[str, TTSEngine]:
    """Pick an engine; falls back through available engines on unavailability.

    Cascade (first available wins):
      override → ENGINE_CONFIG_FILE → REACHY_TTS_ENGINE →
      network (if URL+key configured) → piper → supertonic → espeak

    Soft-prefer network does **not** rewrite the operator engine file and does
    **not** enable the announcement TTS gate.
    """
    candidates: list[str] = []
    if engine_override:
        candidates.append(engine_override)
    # File-configured selection from the WebUI
    if ENGINE_CONFIG_FILE.exists():
        try:
            sel = ENGINE_CONFIG_FILE.read_text().strip().split("\n", 1)[0].strip()
            if sel:
                candidates.append(sel)
        except Exception:
            pass
    env_sel = os.environ.get("REACHY_TTS_ENGINE")
    if env_sel:
        candidates.append(env_sel)
    # Soft-prefer network when credentials are present (before piper default).
    if network_configured():
        candidates.append("network")
    candidates.append(DEFAULT_ENGINE)
    # Documented fallback cascade: piper → supertonic → espeak.
    candidates.append("supertonic")
    # Ensure espeak is always the final fallback
    candidates.append("espeak")

    seen: set[str] = set()
    for c in candidates:
        if c in seen:
            continue
        seen.add(c)
        eng = ENGINES.get(c)
        if eng is None:
            continue
        if eng.is_available():
            return c, eng
    # Should never happen — espeak is "always" available — but type-safe.
    return "espeak", EspeakEngine()


# ---------- top-level speak() ---------------------------------------------

def speak(text: str, *, engine: str | None = None, voice: str | None = None,
          instructions: str | None = None) -> bool:
    """Synthesize + play. Returns True on success.

    Gated by the master TTS toggle (:mod:`tts.gate`, DEFAULT OFF / WIP):
    when disabled this is a silent no-op so announcements never talk over /
    mismatch the conversation agent's own voice.
    """
    text = _prepare_tts_text(text)
    if not text:
        return False
    try:
        from .gate import enabled as tts_enabled
        if not tts_enabled():
            log.info("speak suppressed (tts master gate OFF/WIP) text=%r", text[:60])
            return False
    except Exception:
        # Fail closed — WIP default is silent if the gate can't be read.
        log.debug("tts enabled() check failed; suppressing speak", exc_info=True)
        return False
    engine_id, eng = get_engine(engine)
    voice = resolve_announce_voice(engine_id=engine_id, explicit=voice)
    log.info("speak engine=%s voice=%r text=%r", engine_id, voice, text[:60])
    wav = eng.synthesize_to_wav(text, voice=voice, instructions=instructions)
    if wav is None and engine_id != "espeak":
        # Engine failed — fall through to espeak as last resort.
        log.warning("engine %s returned no wav; falling back to espeak", engine_id)
        wav = EspeakEngine().synthesize_to_wav(text)
        engine_id = "espeak"
    if wav is None:
        log.error("all TTS engines failed for text=%r", text[:60])
        return False
    # Route through the active audio sink (M62): aplay by default; the folded
    # app shell swaps in a MediaAudioSink so subconscious speech shares the one
    # audio device with the conversation loop.
    from .audio_sink import get_sink
    return get_sink().play_blocking(wav)


# ---------- WebUI helpers -------------------------------------------------

def current_selection() -> dict:
    """For the WebUI Voice tab — effective engine + resolved announce voice."""
    engine_id, _ = get_engine()
    voice = resolve_announce_voice(engine_id=engine_id, explicit=None) or ""
    # Provenance for operator honesty (matrix / debugging).
    voice_source = "engine_default"
    if (os.environ.get("REACHY_TTS_VOICE") or "").strip():
        voice_source = "env"
    elif read_voice_selection():
        voice_source = "file"
    elif engine_id == "network":
        voice_source = "network_env"
    elif engine_id == "piper":
        voice_source = "persona_or_default"
    return {
        "engine_id": engine_id,
        "voice": voice,
        "voice_source": voice_source,
        "network_configured": network_configured(),
        "available_engines": [
            {"id": eid, "available": e.is_available()}
            for eid, e in ENGINES.items()
        ],
        "voices_by_engine": {
            eid: list_voices(eid) for eid in ENGINES.keys()
        },
    }


def set_selection(engine_id: str) -> None:
    """Persist a chosen engine via the config file."""
    ENGINE_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ENGINE_CONFIG_FILE.with_suffix(ENGINE_CONFIG_FILE.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(engine_id.strip() + "\n")
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(ENGINE_CONFIG_FILE)

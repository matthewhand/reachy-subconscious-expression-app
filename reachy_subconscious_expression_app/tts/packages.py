"""Optional on-device TTS packages (piper / supertonic) — install + uninstall.

These engines pull **large** wheels + model caches (piper-tts ~25 MB wheel,
piper voice ONNX ~50 MB each under ``~/.cache/huggingface``, supertonic models
under ``~/.cache/supertonic``). They are **optional**: the app runs fine with
espeak + network TTS only. Operators install them from the Voice tab when
trying voices, then uninstall to reclaim disk.

Safety:
  * Only the two engine packages are ever pip-installed / uninstalled.
  * Shared deps (``onnxruntime``, ``huggingface-hub``, ``numpy``, …) are
    left alone — other apps in apps_venv need them.
  * Model caches for the engine are wiped on uninstall.
  * ``sys.modules`` + in-process engine caches are purged so
    ``is_available()`` flips without a service restart.

The install/uninstall routes run ``sys.executable -m pip …`` against the
live venv the WebUI is running in (editable install on the robot).
"""

from __future__ import annotations

import importlib
import importlib.metadata as importlib_metadata
import importlib.util
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

log = logging.getLogger("tts.packages")

# pip package names (what you type after `pip install`).
PIP_PIPER = "piper-tts"
PIP_SUPERTONIC = "supertonic"

# Import names (what `import X` uses) — differ from pip for piper.
IMPORT_PIPER = "piper"
IMPORT_SUPERTONIC = "supertonic"

# HuggingFace hub layout for piper voice ONNX files (hf_hub_download).
PIPER_HF_REPO = "rhasspy/piper-voices"
PIPER_HF_CACHE_DIRNAME = "models--rhasspy--piper-voices"

# Supertonic's own cache (see supertonic.config.DEFAULT_CACHE_DIR).
def _supertonic_cache_dir() -> Path:
    raw = os.environ.get("SUPERTONIC_CACHE_DIR")
    if raw:
        return Path(raw)
    return Path.home() / ".cache" / "supertonic"


def _hf_hub_root() -> Path:
    raw = os.environ.get("HF_HOME") or os.environ.get("HUGGINGFACE_HUB_CACHE")
    if raw:
        p = Path(raw)
        # HUGGINGFACE_HUB_CACHE may already point at …/hub
        if p.name == "hub":
            return p
        return p / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


@dataclass(frozen=True)
class OptionalEngine:
    """One installable on-device TTS engine."""

    engine_id: str                 # "piper" | "supertonic" — matches ENGINES keys
    label: str
    pip_packages: tuple[str, ...]  # pip install targets (extras-safe names)
    import_name: str               # primary import that is_available() probes
    extra: str                     # pyproject optional-dependency group name
    description: str
    # Approximate size strings for the UI before install (honest-ish).
    size_hint: str


OPTIONAL_ENGINES: dict[str, OptionalEngine] = {
    "piper": OptionalEngine(
        engine_id="piper",
        label="Piper (on-device neural)",
        pip_packages=(PIP_PIPER,),
        import_name=IMPORT_PIPER,
        extra="tts-piper",
        description=(
            "Fast local neural TTS. Voices download on first use from "
            "rhasspy/piper-voices (~50 MB each). Shared with some other "
            "Reachy apps in apps_venv."
        ),
        size_hint="~25 MB package + ~50 MB per voice model",
    ),
    "supertonic": OptionalEngine(
        engine_id="supertonic",
        label="Supertonic (on-device neural)",
        pip_packages=(PIP_SUPERTONIC,),
        import_name=IMPORT_SUPERTONIC,
        extra="tts-supertonic",
        description=(
            "High-quality local neural TTS (ONNX). Models auto-download to "
            "~/.cache/supertonic on first use. Shared with some other Reachy "
            "apps in apps_venv."
        ),
        size_hint="~0.1 MB package + large model cache on first use",
    ),
}


# ---------- disk accounting ------------------------------------------------


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    try:
        if path.is_file():
            return path.stat().st_size
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _dist_size_bytes(dist_name: str) -> int:
    """Sum file sizes recorded by the installed distribution, or 0 if absent."""
    try:
        dist = importlib_metadata.distribution(dist_name)
    except importlib_metadata.PackageNotFoundError:
        return 0
    files = dist.files or []
    total = 0
    for f in files:
        try:
            p = Path(dist.locate_file(f))
            if p.is_file():
                total += p.stat().st_size
        except Exception:
            continue
    return total


def _human(n: int) -> str:
    if n <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB"]
    x = float(n)
    for u in units:
        if x < 1024.0 or u == units[-1]:
            if u == "B":
                return f"{int(x)} {u}"
            return f"{x:.1f} {u}"
        x /= 1024.0
    return f"{n} B"


def is_importable(import_name: str) -> bool:
    """True iff ``import import_name`` would succeed right now."""
    try:
        return importlib.util.find_spec(import_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _piper_model_cache() -> Path:
    return _hf_hub_root() / PIPER_HF_CACHE_DIRNAME


def model_cache_paths(engine_id: str) -> list[Path]:
    """Directories holding downloaded models for this engine (may not exist)."""
    if engine_id == "piper":
        return [_piper_model_cache()]
    if engine_id == "supertonic":
        return [_supertonic_cache_dir()]
    return []


# ---------- status ---------------------------------------------------------


@dataclass
class EnginePackageStatus:
    engine_id: str
    label: str
    description: str
    size_hint: str
    extra: str
    pip_packages: list[str]
    import_name: str
    installed: bool
    package_bytes: int
    model_cache_bytes: int
    total_bytes: int
    package_human: str
    model_cache_human: str
    total_human: str
    model_cache_paths: list[str] = field(default_factory=list)
    # True for engines we manage via this module (piper/supertonic).
    manageable: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


def status_for(engine_id: str) -> EnginePackageStatus | None:
    spec = OPTIONAL_ENGINES.get(engine_id)
    if spec is None:
        return None
    installed = is_importable(spec.import_name)
    pkg_bytes = sum(_dist_size_bytes(p) for p in spec.pip_packages)
    caches = model_cache_paths(engine_id)
    cache_bytes = sum(_dir_size_bytes(p) for p in caches)
    total = pkg_bytes + cache_bytes
    return EnginePackageStatus(
        engine_id=spec.engine_id,
        label=spec.label,
        description=spec.description,
        size_hint=spec.size_hint,
        extra=spec.extra,
        pip_packages=list(spec.pip_packages),
        import_name=spec.import_name,
        installed=installed,
        package_bytes=pkg_bytes,
        model_cache_bytes=cache_bytes,
        total_bytes=total,
        package_human=_human(pkg_bytes),
        model_cache_human=_human(cache_bytes),
        total_human=_human(total),
        model_cache_paths=[str(p) for p in caches],
        manageable=True,
    )


def status_all() -> list[EnginePackageStatus]:
    return [s for eid in OPTIONAL_ENGINES if (s := status_for(eid)) is not None]


# ---------- purge in-process state ----------------------------------------


def _purge_import(import_name: str) -> None:
    """Drop the package (and submodules) from sys.modules so the next
    ``import`` re-resolves from disk — needed after install/uninstall without
    restarting the WebUI process."""
    prefix = import_name + "."
    doomed = [k for k in list(sys.modules) if k == import_name or k.startswith(prefix)]
    for k in doomed:
        sys.modules.pop(k, None)
    importlib.invalidate_caches()


def _purge_engine_runtime_caches(engine_id: str) -> None:
    """Clear lazy-loaded voice/model singletons held by the engine classes."""
    try:
        from . import engines as eng
    except Exception:
        return
    if engine_id == "piper":
        inst = eng.ENGINES.get("piper")
        if inst is not None and hasattr(inst, "_voice_cache"):
            try:
                inst._voice_cache.clear()  # type: ignore[attr-defined]
            except Exception:
                pass
    if engine_id == "supertonic":
        inst = eng.ENGINES.get("supertonic")
        if inst is not None and hasattr(inst, "_tts"):
            try:
                inst._tts = None  # type: ignore[attr-defined]
            except Exception:
                pass


def _rm_tree(path: Path) -> int:
    """Remove a file/dir tree; return bytes freed (best-effort)."""
    if not path.exists():
        return 0
    freed = _dir_size_bytes(path)
    try:
        if path.is_file() or path.is_symlink():
            path.unlink()
        else:
            shutil.rmtree(path)
    except OSError as e:
        log.warning("failed to remove %s: %s", path, e)
        return 0
    return freed


def _clear_model_caches(engine_id: str) -> int:
    freed = 0
    for p in model_cache_paths(engine_id):
        freed += _rm_tree(p)
    return freed


# ---------- pip -----------------------------------------------------------


class PackageError(RuntimeError):
    """Raised when install/uninstall fails with an operator-facing message."""


def _pip_cmd(*args: str, timeout_s: float = 600.0) -> subprocess.CompletedProcess:
    """Run ``sys.executable -m pip …``; capture output; never raise on rc≠0."""
    cmd = [sys.executable, "-m", "pip", *args]
    log.info("pip: %s", " ".join(cmd))
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise PackageError(
            f"pip timed out after {timeout_s:.0f}s: {' '.join(cmd)}"
        ) from e
    except OSError as e:
        raise PackageError(f"could not run pip: {e}") from e


def install(engine_id: str) -> dict:
    """Install the pip package(s) for an optional engine. Returns a status dict.

    Idempotent: already-installed packages just re-confirm availability.
    """
    spec = OPTIONAL_ENGINES.get(engine_id)
    if spec is None:
        raise PackageError(
            f"unknown optional engine {engine_id!r}; "
            f"choose one of {sorted(OPTIONAL_ENGINES)}"
        )
    t0 = time.monotonic()
    # Prefer the named extra when this package itself is installed editable,
    # but fall back to bare pip package names so a non-editable deploy still
    # works: `pip install 'reachy_subconscious_expression_app[tts-piper]'`
    # needs the project on the index; bare `piper-tts` always works from PyPI.
    rc = _pip_cmd("install", "--upgrade", *spec.pip_packages)
    if rc.returncode != 0:
        tail = (rc.stderr or rc.stdout or "").strip()[-800:]
        raise PackageError(f"pip install failed (rc={rc.returncode}): {tail}")
    _purge_import(spec.import_name)
    _purge_engine_runtime_caches(engine_id)
    st = status_for(engine_id)
    assert st is not None
    if not st.installed:
        raise PackageError(
            f"pip reported success but import {spec.import_name!r} still fails "
            f"— check the venv ({sys.executable})"
        )
    elapsed = time.monotonic() - t0
    log.info("installed %s in %.1fs (%s)", engine_id, elapsed, st.total_human)
    return {
        "ok": True,
        "action": "install",
        "engine_id": engine_id,
        "elapsed_s": round(elapsed, 2),
        "status": st.as_dict(),
        "pip_stdout_tail": (rc.stdout or "")[-400:],
    }


def uninstall(engine_id: str, *, clear_models: bool = True) -> dict:
    """Uninstall the pip package(s) + optionally wipe model caches.

    Does **not** remove shared deps (onnxruntime, huggingface-hub, …).
    """
    spec = OPTIONAL_ENGINES.get(engine_id)
    if spec is None:
        raise PackageError(
            f"unknown optional engine {engine_id!r}; "
            f"choose one of {sorted(OPTIONAL_ENGINES)}"
        )
    t0 = time.monotonic()
    # --yes so pip doesn't prompt; we never touch unrelated packages.
    rc = _pip_cmd("uninstall", "--yes", *spec.pip_packages)
    # pip returns 0 even when the package wasn't installed ("Skipping …").
    if rc.returncode != 0:
        tail = (rc.stderr or rc.stdout or "").strip()[-800:]
        raise PackageError(f"pip uninstall failed (rc={rc.returncode}): {tail}")

    freed_models = 0
    if clear_models:
        freed_models = _clear_model_caches(engine_id)

    _purge_import(spec.import_name)
    _purge_engine_runtime_caches(engine_id)

    st = status_for(engine_id)
    assert st is not None
    elapsed = time.monotonic() - t0
    log.info(
        "uninstalled %s in %.1fs (models freed %s)",
        engine_id, elapsed, _human(freed_models),
    )
    return {
        "ok": True,
        "action": "uninstall",
        "engine_id": engine_id,
        "elapsed_s": round(elapsed, 2),
        "models_freed_bytes": freed_models,
        "models_freed_human": _human(freed_models),
        "status": st.as_dict(),
        "pip_stdout_tail": (rc.stdout or "")[-400:],
        "warning": (
            "Other Reachy apps in apps_venv that declared this package as a "
            "dependency (e.g. reachy_mini_reactions) will also lose it until "
            "they reinstall."
        ),
    }


def known_engine_ids() -> Iterable[str]:
    return OPTIONAL_ENGINES.keys()

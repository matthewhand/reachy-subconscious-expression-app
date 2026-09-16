"""Hosted demo: WebUI with mocked robot state (no guardian, no motors).

Enable with ``REACHY_DEMO=1`` or ``python -m …webui --demo``. See docs/DEMO.md
and GitHub issue #30.
"""
from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("webui.demo")

DEMO_ENV = "REACHY_DEMO"
_TRUE = ("1", "true", "yes", "on")

_lock = threading.Lock()
_installed = False
_orig_write = None
_mode = "IDLE"
_guard = False
_armed = True


def enabled() -> bool:
    return os.environ.get(DEMO_ENV, "").strip().lower() in _TRUE


def apply_env() -> Path:
    """Isolate state + disable live-adjacent services. Call before uvicorn."""
    os.environ[DEMO_ENV] = "1"
    root = Path(os.environ.get("REACHY_DEMO_DIR") or (
        Path(tempfile.gettempdir()) / "reachy-demo"))
    root.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("XDG_STATE_HOME", str(root / "xdg-state"))
    os.environ.setdefault("XDG_CONFIG_HOME", str(root / "xdg-config"))
    os.environ.setdefault("REACHY_AUTH_MODE", "off")
    os.environ.setdefault("REACHY_INTEGRATIONS_DISABLED", "1")
    os.environ.setdefault("WEBUI_TLS_PORT", "0")
    try:
        from ..core.ephemeral_paths import EPHEMERAL_PATHS
        ipc = root / "ipc"
        ipc.mkdir(parents=True, exist_ok=True)
        for spec in EPHEMERAL_PATHS.values():
            env = spec.get("env")
            default = spec.get("default") or ""
            if env and env not in os.environ:
                name = Path(str(default)).name or env.lower()
                os.environ[env] = str(ipc / name)
    except Exception:
        log.debug("demo: ephemeral path remap skipped", exc_info=True)
    log.info("demo env root=%s auth=%s", root, os.environ.get("REACHY_AUTH_MODE"))
    return root


def _posters() -> dict[str, Path]:
    base = Path(__file__).resolve().parent / "static" / "mode-poses"
    return {
        "SLEEPING": base / "sleep.jpg",
        "IDLE": base / "active.jpg",
        "GUARD": base / "guard.jpg",
        "PUPPET": base / "puppet.jpg",
    }


def _publish_poster(kind: str) -> None:
    from ..core import live_contracts
    posters = _posters()
    path = posters.get(kind) or posters["IDLE"]
    try:
        if path.is_file():
            live_contracts.write_camera_frame(path.read_bytes())
    except Exception:
        log.debug("demo: poster publish failed", exc_info=True)


def _write_state() -> None:
    from ..core import live_contracts
    global _mode, _guard, _armed
    st = "SLEEPING" if _mode == "SLEEPING" else (
        "IDLE" if _mode in ("IDLE", "GUARD") else "IDLE")
    live_contracts.write_guardian_state(
        st,
        wake_word_armed=_armed,
        guard_mode_engaged=_guard,
    )
    poster = "SLEEPING" if _mode == "SLEEPING" else (
        "GUARD" if _guard else "IDLE")
    _publish_poster(poster)


def apply_verb(verb: str, arg: str | None = None) -> None:
    """Mutate mocked guardian state. Never talks to motors."""
    global _mode, _guard, _armed
    token = (verb or "").split(":", 1)[0].strip()
    extra = arg if arg is not None else (
        verb.split(":", 1)[1] if ":" in (verb or "") else None)
    with _lock:
        from ..core import live_contracts as lc
        if token == lc.VERB_SLEEP:
            _mode = "SLEEPING"
            _guard = False
            _armed = True
        elif token in (lc.VERB_WAKE, lc.VERB_SIMULATE_WAKE):
            _mode = "IDLE"
            _guard = False
            _armed = extra is None  # wake starts chat → listening off-ish
            _armed = True
        elif token == lc.VERB_ENTER_GUARD:
            _mode = "IDLE"
            _guard = True
            _armed = True
        elif token == lc.VERB_EXIT_GUARD:
            _guard = False
        elif token == lc.VERB_KILL_MOTORS:
            _mode = "SLEEPING"
            _guard = False
            _armed = True
        elif token == lc.VERB_TERMINATE_CONV:
            _armed = True
        elif token == lc.VERB_CAPTURE:
            pass
        _write_state()
        log.info("demo verb=%s mode=%s guard=%s", token, _mode, _guard)


def _patched_write(verb: str, *, arg: str | None = None, path=None) -> bool:
    apply_verb(verb, arg)
    return True


def seed() -> None:
    global _mode, _guard, _armed
    _mode = "IDLE"
    _guard = False
    _armed = True
    _write_state()


def install() -> None:
    """Patch live_contracts so control verbs stay in-process. Idempotent.

    Always remaps IPC under the demo dir first so ``REACHY_DEMO=1`` without
    ``--demo`` cannot clobber a live robot's ``/tmp/reachy-*`` files.
    """
    global _installed, _orig_write
    if not enabled() or _installed:
        return
    apply_env()
    from ..core import live_contracts
    _orig_write = live_contracts.write_guardian_request
    live_contracts.write_guardian_request = _patched_write  # type: ignore[assignment]
    seed()
    _installed = True
    log.info("demo mode installed — control verbs are mocked")


def snapshot() -> dict:
    with _lock:
        return {"mode": _mode, "guard": _guard, "armed": _armed, "demo": True}

"""Per-primitive animation sound policy + silent/sound pick filters.

Emotions in ``pollen-robotics/reachy-mini-emotions-library`` often ship a
sidecar audio file (``.ogg`` / ``.wav`` / …) next to the move JSON. The SDK
``play_move(..., sound=True)`` plays it by default. Dances are procedural and
have no sidecars.

This module is the **single policy** operators and other UI surfaces share:

* Detect whether a primitive **has** a sound sidecar (``has_sound``).
* Persist which with-sound primitives are **allowed** to play that sound
  (default: allowed). Silent primitives are never forced to make sound.
* Group the live catalog into **with-sound** vs **silent** for Settings.
* Filter name lists for pick/random UIs: ``all`` | ``silent`` | ``sound``.

Playback consults :func:`play_sound_for` at ``play_move`` time so a disabled
sidecar stays quiet without stripping the motion.

Persistence (XDG state, survives reboot)::

    ~/.local/state/reachy/animation-audio.json
    {
      "enabled": false,                      # master gate — default OFF (mute all sidecars)
      "disabled_sound": ["laughing1", ...],  # has_sound names muted by operator
      "pick_filter": "all",                  # all | silent | sound — ambient picks
      "pre_silent_volume": null              # ALSA % latched while master OFF (belt+braces)
    }

When the master gate turns **completely silent** (``enabled=false``), we also
snap ALSA playback volume to **0%** and remember the previous level in
``pre_silent_volume``. Re-enabling restores that level. Sidecar mute alone is
not enough if something else still speaks through the speaker.

Env override of the file path: ``REACHY_ANIMATION_AUDIO_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Iterable, Literal, Sequence

from ..core.state_paths import persistent_path

log = logging.getLogger("animation_audio")

POLICY_FILE: Path = persistent_path(
    "REACHY_ANIMATION_AUDIO_FILE", "animation-audio"
)

# Same order as reachy_mini.motion.recorded_move.SOUND_EXTENSIONS
SOUND_EXTENSIONS: tuple[str, ...] = (
    ".wav", ".mp3", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac",
)

PickFilter = Literal["all", "silent", "sound"]
VALID_PICK_FILTERS: frozenset[str] = frozenset({"all", "silent", "sound"})

_lock = threading.RLock()
# name -> has sidecar (cached; rebuild on catalog refresh)
_has_sound_cache: dict[str, bool] | None = None
_policy_cache: dict | None = None
# Cached HF emotions-library snapshot roots (glob ranking is expensive).
_dataset_roots_cache: list[Path] | None = None


# ---------- persistence ----------------------------------------------------


def _empty_policy() -> dict:
    # Master gate ships OFF so emotion/dance sidecars stay silent until the
    # operator turns them on in Settings → Animation audio.
    return {
        "enabled": False,
        "disabled_sound": [],
        "pick_filter": "all",
        "pre_silent_volume": None,
    }


def _normalize_policy(raw: dict) -> dict:
    """Coerce a raw policy dict to the on-disk contract (defaults applied)."""
    disabled = raw.get("disabled_sound") or []
    if not isinstance(disabled, list):
        disabled = []
    disabled = [str(x) for x in disabled if str(x).strip()]
    pf = str(raw.get("pick_filter") or "all").strip().lower()
    if pf not in VALID_PICK_FILTERS:
        pf = "all"
    # Master gate: default OFF when key missing (quiet by default).
    if "enabled" in raw:
        enabled = bool(raw.get("enabled"))
    else:
        enabled = False
    psv = raw.get("pre_silent_volume", None)
    if psv is not None:
        try:
            psv = max(0, min(100, int(psv)))
        except (TypeError, ValueError):
            psv = None
    return {
        "enabled": enabled,
        "disabled_sound": disabled,
        "pick_filter": pf,
        "pre_silent_volume": psv,
    }


def _default_volume_controller():
    """Build an ALSA VolumeController (injectable in tests)."""
    from ..audio.volume import VolumeController
    return VolumeController()


def _read_policy() -> dict:
    global _policy_cache
    with _lock:
        if _policy_cache is not None:
            return dict(_policy_cache)
        p = POLICY_FILE
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not a dict")
            _policy_cache = _normalize_policy(raw)
        except FileNotFoundError:
            _policy_cache = _empty_policy()
        except Exception:
            log.debug("animation-audio policy read failed; defaults", exc_info=True)
            _policy_cache = _empty_policy()
        return dict(_policy_cache)


def _write_policy(policy: dict) -> None:
    global _policy_cache
    p = POLICY_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = _normalize_policy(policy)
    payload["disabled_sound"] = sorted(set(payload.get("disabled_sound") or []))
    tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    with _lock:
        _policy_cache = payload


def invalidate_policy_cache() -> None:
    """Test helper / after external file rewrite."""
    global _policy_cache
    with _lock:
        _policy_cache = None


def invalidate_sound_cache() -> None:
    """Drop has-sound detections (e.g. after library update)."""
    global _has_sound_cache, _dataset_roots_cache
    with _lock:
        _has_sound_cache = None
        _dataset_roots_cache = None


# ---------- has-sound detection --------------------------------------------


def _emotions_dataset_roots() -> list[Path]:
    """Candidate roots for the HF emotions library (cached snapshots).

    Ranking snapshots by JSON count is O(files) — cache so per-name probes
    do not re-walk the hub tree on every call.
    """
    global _dataset_roots_cache
    with _lock:
        if _dataset_roots_cache is not None:
            return list(_dataset_roots_cache)
    roots: list[Path] = []
    hub = Path.home() / ".cache" / "huggingface" / "hub"
    base = hub / "datasets--pollen-robotics--reachy-mini-emotions-library"
    snaps = base / "snapshots"
    if snaps.is_dir():
        # Prefer snapshot with the most JSON moves.
        ranked = sorted(
            (p for p in snaps.iterdir() if p.is_dir()),
            key=lambda p: sum(1 for _ in p.glob("*.json")),
            reverse=True,
        )
        roots.extend(ranked)
    # HF_HOME override
    hf = os.environ.get("HF_HOME") or os.environ.get("HUGGINGFACE_HUB_CACHE")
    if hf:
        alt = Path(hf)
        if alt.name != "hub":
            alt = alt / "hub"
        snaps2 = alt / "datasets--pollen-robotics--reachy-mini-emotions-library" / "snapshots"
        if snaps2.is_dir():
            ranked = sorted(
                (p for p in snaps2.iterdir() if p.is_dir()),
                key=lambda p: sum(1 for _ in p.glob("*.json")),
                reverse=True,
            )
            for r in ranked:
                if r not in roots:
                    roots.append(r)
    with _lock:
        _dataset_roots_cache = list(roots)
    return roots


def _local_emotion_presence(name: str) -> bool | None:
    """Disk probe for emotion sound without loading move JSON.

    Returns:
      True  — ``name.json`` found and a sidecar (``.ogg``/…) sits beside it
      False — ``name.json`` found but no sidecar
      None  — name not present under any local emotions-library root
    """
    for root in _emotions_dataset_roots():
        for base in (root, root / "data"):
            j = base / f"{name}.json"
            if not j.exists():
                continue
            for ext in SOUND_EXTENSIONS:
                if j.with_suffix(ext).exists():
                    return True
            return False
    return None


def _sidecar_on_disk(name: str) -> bool:
    return _local_emotion_presence(name) is True


# Reuse one RecordedMoves handle if SDK fallback is ever needed (never per-name).
_sdk_moves = None
_sdk_moves_lock = threading.Lock()


def _sdk_recorded_moves():
    global _sdk_moves
    with _sdk_moves_lock:
        if _sdk_moves is False:
            return None
        if _sdk_moves is not None:
            return _sdk_moves
        try:
            from reachy_mini.motion.recorded_move import RecordedMoves
            _sdk_moves = RecordedMoves("pollen-robotics/reachy-mini-emotions-library")
            return _sdk_moves
        except Exception:
            _sdk_moves = False
            return None


def _sidecar_via_sdk(name: str) -> bool | None:
    """Try SDK RecordedMoves.sound_path. None = SDK unavailable / failed.

    Prefer :func:`_local_emotion_presence` first — ``moves.get`` loads the full
    move JSON and will peg the webui event loop if done for every primitive.
    """
    moves = _sdk_recorded_moves()
    if moves is None:
        return None
    try:
        if name not in moves.list_moves():
            return False
        rec = moves.get(name)
        return getattr(rec, "sound_path", None) is not None
    except Exception:
        return None


def detect_has_sound(name: str, *, kind: str | None = None) -> bool:
    """True if this primitive ships a playable animation sound sidecar.

    Dances (procedural) → False. Emotions → **disk first** (O(exists)), then
    optional SDK fallback only when the name is not present locally.
    """
    if kind == "dance":
        return False
    if kind is None:
        # Infer from registry when available
        try:
            from .primitives import default_registry
            prim = default_registry().get(name)
            if prim is not None and prim.kind == "dance":
                return False
        except Exception:
            pass
    local = _local_emotion_presence(name)
    if local is not None:
        return local
    sdk = _sidecar_via_sdk(name)
    if sdk is not None:
        return bool(sdk)
    return False


def _build_has_sound_map() -> dict[str, bool]:
    """Build name→has_sound using disk-first detect (fast). Avoids SDK JSON loads.

    Always goes through :func:`detect_has_sound` so unit tests can monkeypatch it.
    """
    out: dict[str, bool] = {}
    try:
        from .primitives import default_registry
        reg = default_registry()
        # Warm roots once before N probes (avoid re-ranking snapshots per name).
        _emotions_dataset_roots()
        for name in reg.dances():
            out[name] = False
        for name in reg.emotions():
            out[name] = detect_has_sound(name, kind="emotion")
    except Exception:
        log.warning("animation-audio: registry load failed; empty has-sound map",
                    exc_info=True)
    return out


def has_sound_map(*, refresh: bool = False) -> dict[str, bool]:
    """Cached ``name -> has_sidecar`` for the live catalog."""
    global _has_sound_cache
    with _lock:
        if _has_sound_cache is None or refresh:
            t0 = time.monotonic()
            _has_sound_cache = _build_has_sound_map()
            log.info(
                "animation-audio: has_sound map built (%d names, %.2fs)",
                len(_has_sound_cache),
                time.monotonic() - t0,
            )
        return dict(_has_sound_cache)


def counts_summary(*, refresh: bool = False) -> dict[str, int]:
    """Lightweight counts for ``/state`` / chips — no full catalog lists.

    Safe to call on every WS tick once the map is warm; first call builds the
    disk-backed has_sound cache (~1s on Pi, not minutes).
    """
    hmap = has_sound_map(refresh=refresh)
    disabled = set(_read_policy().get("disabled_sound") or [])
    with_sound = 0
    silent = 0
    sound_disabled = 0
    for name, has in hmap.items():
        if has:
            with_sound += 1
            if name in disabled:
                sound_disabled += 1
        else:
            silent += 1
    return {
        "with_sound": with_sound,
        "silent": silent,
        "sound_disabled": sound_disabled,
        "total": len(hmap),
    }


def has_sound(name: str) -> bool:
    m = has_sound_map()
    if name in m:
        return m[name]
    return detect_has_sound(name)


# ---------- allow / deny sound ---------------------------------------------


def sound_enabled() -> bool:
    """Master gate: when False, no animation sidecar audio plays (any name).

    Defaults OFF so sidecars stay muted until Settings → Animation audio.
    """
    return bool(_read_policy().get("enabled", False))


def pre_silent_volume() -> int | None:
    """Latched speaker % while master SFX is completely silent, else None."""
    psv = _read_policy().get("pre_silent_volume")
    if psv is None:
        return None
    try:
        return max(0, min(100, int(psv)))
    except (TypeError, ValueError):
        return None


def rewrite_pre_silent_volume(pct: int) -> bool:
    """Update the mute-all volume latch without changing master on/off.

    Used by night-volume when day restores while speakers are still mute-all:
    unmute must restore the *day* level, not the night dim % captured at mute.
    No-op (returns False) if master is on or no latch is active.
    """
    pol = _read_policy()
    if bool(pol.get("enabled", False)):
        return False
    if pol.get("pre_silent_volume") is None:
        return False
    try:
        latched = max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        return False
    pol["pre_silent_volume"] = latched
    _write_policy(pol)
    return True


def set_playback_volume(pct: int, *, volume_ctl: object | None = None) -> dict:
    """Set ALSA playback % for the topbar volume control.

    * Always clamps to 0..100.
    * If mute-all is active (master off + latched ``pre_silent_volume``) and
      the operator picks a level **> 0**, exit mute-all (master on, clear
      latch) and apply the *operator* level — not the old latch.
    * Setting 0 alone does **not** create a mute-all latch (that remains a
      deliberate SFX menu action).
    * Never raises; returns a status dict for the WebUI.
    """
    try:
        target = max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "volume_pct must be an integer 0..100"}

    ctl = volume_ctl if volume_ctl is not None else _default_volume_controller()
    pol = _read_policy()
    master_on = bool(pol.get("enabled", False))
    latch = pol.get("pre_silent_volume")
    mute_all = (not master_on) and (latch is not None)
    info: dict = {
        "ok": True,
        "volume_pct": target,
        "speakers_muted": False,
        "unmuted_from_mute_all": False,
        "animation_sound_enabled": master_on,
        "pre_silent_volume": latch,
    }

    if mute_all and target > 0:
        pol["enabled"] = True
        pol["pre_silent_volume"] = None
        _write_policy(pol)
        info["unmuted_from_mute_all"] = True
        info["animation_sound_enabled"] = True
        info["pre_silent_volume"] = None
        info["speakers_muted"] = False
        try:
            ok = bool(ctl.set_percent(target))  # type: ignore[attr-defined]
        except Exception:
            log.debug("set_playback_volume after unmute failed", exc_info=True)
            ok = False
        info["ok"] = ok
        if not ok:
            info["error"] = "amixer set failed"
        return info

    if mute_all and target == 0:
        # Stay latched silent; re-assert 0%.
        try:
            ctl.set_percent(0)  # type: ignore[attr-defined]
        except Exception:
            log.debug("set_playback_volume reassert 0 failed", exc_info=True)
        info["speakers_muted"] = True
        info["animation_sound_enabled"] = False
        info["pre_silent_volume"] = latch
        return info

    try:
        ok = bool(ctl.set_percent(target))  # type: ignore[attr-defined]
    except Exception:
        log.debug("set_playback_volume failed", exc_info=True)
        ok = False
    info["ok"] = ok
    if not ok:
        info["error"] = "amixer set failed"
    # Master-off without latch is rare; leave policy alone.
    info["speakers_muted"] = False
    info["animation_sound_enabled"] = master_on
    return info


def current_playback_volume(*, volume_ctl: object | None = None) -> dict:
    """Read ALSA % + mute-all honesty fields. Never raises."""
    ctl = volume_ctl if volume_ctl is not None else _default_volume_controller()
    pct = None
    try:
        pct = ctl.current_percent()  # type: ignore[attr-defined]
    except Exception:
        log.debug("current_playback_volume read failed", exc_info=True)
        pct = None
    if pct is not None:
        try:
            pct = max(0, min(100, int(pct)))
        except (TypeError, ValueError):
            pct = None
    master_on = bool(sound_enabled())
    latch = pre_silent_volume()
    speakers_muted = (not master_on) and (latch is not None)
    return {
        "volume_pct": pct,
        "speakers_muted": speakers_muted,
        "animation_sound_enabled": master_on,
        "pre_silent_volume": latch,
        "control": getattr(ctl, "control", None),
    }


def set_sound_enabled(
    on: bool,
    *,
    volume_ctl: object | None = None,
    mute_volume: bool = True,
) -> dict:
    """Persist the global animation-SFX master toggle.

    Belt-and-braces for **completely silent** (``on=False``):

    * master gate off → no sidecars play
    * ALSA volume snapped to **0%**, previous level stored as
      ``pre_silent_volume`` (when ``mute_volume=True``)

    Re-enabling (``on=True``) restores the latched volume (if any) and clears
    the latch (when ``mute_volume=True``). Volume failures are best-effort (never raise).

    When ``mute_volume=False``, toggling SFX affects only the animation sound gate
    without touching the ALSA playback volume or the pre-silent latch.

    Returns a small status dict (``volume_pct``, ``pre_silent_volume``, …)
    for UI flash messages.
    """
    pol = _read_policy()
    was = bool(pol.get("enabled", False))
    on = bool(on)
    info: dict = {"enabled": on}

    if not mute_volume:
        pol["enabled"] = on
        _write_policy(pol)
        info["was_enabled"] = was
        log.info(
            "animation sound %s (volume preserved)",
            "enabled" if on else "disabled",
        )
        return info

    if not on:
        # Completely silent: latch level once, always re-assert 0%.
        ctl = volume_ctl if volume_ctl is not None else _default_volume_controller()
        latched = pol.get("pre_silent_volume")
        if latched is None:
            try:
                cur = ctl.current_percent()  # type: ignore[attr-defined]
            except Exception:
                cur = None
            if cur is None:
                cur = 100
            try:
                latched = max(0, min(100, int(cur)))
            except (TypeError, ValueError):
                latched = 100
            pol["pre_silent_volume"] = latched
        else:
            try:
                latched = max(0, min(100, int(latched)))
            except (TypeError, ValueError):
                latched = 100
                pol["pre_silent_volume"] = latched
        try:
            ctl.set_percent(0)  # type: ignore[attr-defined]
        except Exception:
            log.debug("animation silent: volume set 0 failed (non-fatal)",
                      exc_info=True)
        pol["enabled"] = False
        _write_policy(pol)
        info["volume_pct"] = 0
        info["pre_silent_volume"] = latched
        log.info(
            "animation sound master disabled (sidecars off + volume 0%%; latched %s%%)",
            latched,
        )
        return info

    # Re-enable: restore latched volume, then clear latch.
    restore = pol.get("pre_silent_volume")
    pol["enabled"] = True
    pol["pre_silent_volume"] = None
    _write_policy(pol)
    if restore is not None:
        try:
            restore_i = max(0, min(100, int(restore)))
        except (TypeError, ValueError):
            restore_i = 100
        ctl = volume_ctl if volume_ctl is not None else _default_volume_controller()
        try:
            ctl.set_percent(restore_i)  # type: ignore[attr-defined]
        except Exception:
            log.debug("animation sound enable: volume restore failed (non-fatal)",
                      exc_info=True)
        info["volume_pct"] = restore_i
        info["volume_restored"] = True
        log.info(
            "animation sound master enabled (volume restored to %s%%)",
            restore_i,
        )
    else:
        log.info("animation sound master enabled")
    # Silence unused var when was was only for docs/debug
    info["was_enabled"] = was
    return info


def sound_allowed(name: str) -> bool:
    """Per-primitive policy: may this primitive's sidecar play (if master on)?

    Does **not** consult the master gate — UI lists keep individual prefs.
    Playback uses :func:`play_sound_for`, which applies the master too.

    Silent (no sidecar) names return True (nothing to mute). Default for
    with-sound names is allowed until listed in ``disabled_sound``.
    """
    pol = _read_policy()
    disabled = set(pol.get("disabled_sound") or [])
    return name not in disabled


def set_sound_allowed(name: str, allowed: bool) -> None:
    """Persist per-primitive allow/deny for animation sound."""
    name = str(name).strip()
    if not name:
        raise ValueError("empty primitive name")
    pol = _read_policy()
    disabled = set(pol.get("disabled_sound") or [])
    if allowed:
        disabled.discard(name)
    else:
        disabled.add(name)
    pol["disabled_sound"] = sorted(disabled)
    _write_policy(pol)
    log.info("animation sound %s for %r", "allowed" if allowed else "disabled", name)


def set_sound_allowed_bulk(updates: dict[str, bool]) -> int:
    """Apply many toggles. Returns number of names touched."""
    if not updates:
        return 0
    pol = _read_policy()
    disabled = set(pol.get("disabled_sound") or [])
    n = 0
    for name, allowed in updates.items():
        name = str(name).strip()
        if not name:
            continue
        n += 1
        if allowed:
            disabled.discard(name)
        else:
            disabled.add(name)
    pol["disabled_sound"] = sorted(disabled)
    _write_policy(pol)
    return n


_CHAT_STATES = frozenset({"LISTENING", "THINKING", "SPEAKING", "MUTED"})


def _sfx_ok_for_lifecycle(*, context: str | None) -> bool:
    """SFX only in Active-not-chat, or an explicit Guard detection play.

    Chat (LISTENING/THINKING/SPEAKING/MUTED) always mutes sidecars so they
    don't talk over the conversation. Sleep is silent. Guard patrol motion
    is silent unless ``context='guard_detect'``. Missing guardian state
    fails open so unit tests / offline playback keep prior behaviour.
    """
    if context == "guard_detect":
        return True
    try:
        from ..core.live_contracts import read_guardian_state
        gs = read_guardian_state()
    except Exception:
        return True
    if not isinstance(gs, dict) or not gs.get("state"):
        return True
    state = str(gs.get("state") or "").upper()
    if state in _CHAT_STATES:
        return False
    if gs.get("guard_mode_engaged"):
        return False
    if state == "SLEEPING":
        return False
    return True


def play_sound_for(name: str, *, context: str | None = None) -> bool:
    """Whether ``play_move(..., sound=…)`` should pass True for this name.

    True only when the master gate is on, the move **has** a sidecar, the
    operator has not disabled that name, and the lifecycle allows SFX
    (Active not-chat, or ``context='guard_detect'``). Silent moves always
    False.
    """
    if not sound_enabled():
        return False
    if not has_sound(name):
        return False
    if not sound_allowed(name):
        return False
    return _sfx_ok_for_lifecycle(context=context)


# ---------- pick filter (reusable for random / UI) -------------------------


def pick_filter() -> PickFilter:
    pf = str(_read_policy().get("pick_filter") or "all")
    return pf if pf in VALID_PICK_FILTERS else "all"  # type: ignore[return-value]


def set_pick_filter(mode: str) -> None:
    mode = str(mode).strip().lower()
    if mode not in VALID_PICK_FILTERS:
        raise ValueError(f"pick_filter must be one of {sorted(VALID_PICK_FILTERS)}")
    pol = _read_policy()
    pol["pick_filter"] = mode
    _write_policy(pol)
    log.info("animation pick_filter set to %s", mode)


def is_silent_when_played(name: str) -> bool:
    """True if playing this primitive will not emit animation audio."""
    return not play_sound_for(name)


def filter_names(
    names: Sequence[str],
    mode: str | None = None,
) -> list[str]:
    """Filter primitive names by audio behaviour.

    * ``all`` — unchanged order, all names kept
    * ``silent`` — only names that play **without** animation sound
      (no sidecar, or sidecar disabled)
    * ``sound`` — only names that **would** play a sidecar (has_sound + allowed)

    ``mode=None`` uses the persisted :func:`pick_filter`.
    """
    m = (mode if mode is not None else pick_filter()).strip().lower()
    if m not in VALID_PICK_FILTERS:
        m = "all"
    if m == "all":
        return list(names)
    if m == "silent":
        return [n for n in names if is_silent_when_played(n)]
    # sound
    return [n for n in names if play_sound_for(n)]


def filter_registry_names(
    mode: str | None = None,
    *,
    kind: str | None = None,
) -> list[str]:
    """All live registry names (optionally kind-filtered) after audio filter."""
    from .primitives import default_registry
    reg = default_registry()
    if kind == "dance":
        names = sorted(reg.dances())
    elif kind == "emotion":
        names = sorted(reg.emotions())
    else:
        names = sorted(reg.all())
    return filter_names(names, mode)


# ---------- catalog for Settings UI ----------------------------------------


def catalog(*, refresh_has_sound: bool = False) -> dict:
    """Full Animation-audio catalog for the Settings page + APIs.

    Returns::

        {
          "enabled": true|false,   # master gate
          "pick_filter": "all"|"silent"|"sound",
          "counts": {"with_sound": N, "silent": M, "sound_disabled": K},
          "with_sound": [ {name, kind, description, has_sound, sound_allowed, plays_sound}, ... ],
          "silent":     [ ... ],
        }
    """
    from .primitives import default_registry

    reg = default_registry()
    hmap = has_sound_map(refresh=refresh_has_sound)
    pol = _read_policy()
    disabled = set(pol.get("disabled_sound") or [])
    master_on = bool(pol.get("enabled", False))

    with_sound: list[dict] = []
    silent: list[dict] = []
    for name, prim in sorted(reg.all().items(), key=lambda kv: kv[0]):
        has = hmap.get(name, detect_has_sound(name, kind=prim.kind))
        allowed = name not in disabled
        entry = {
            "name": name,
            "kind": prim.kind,
            "description": prim.description or "",
            "has_sound": has,
            "sound_allowed": allowed,
            # Actual playback (master + per-name)
            "plays_sound": bool(master_on and has and allowed),
        }
        if has:
            with_sound.append(entry)
        else:
            silent.append(entry)

    return {
        "enabled": master_on,
        "pick_filter": pol.get("pick_filter") or "all",
        "pre_silent_volume": pol.get("pre_silent_volume"),
        "counts": {
            "with_sound": len(with_sound),
            "silent": len(silent),
            "sound_disabled": sum(1 for e in with_sound if not e["sound_allowed"]),
            "total": len(with_sound) + len(silent),
        },
        "with_sound": with_sound,
        "silent": silent,
    }

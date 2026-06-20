"""M70 — power-state controller with ripple effects.

The robot behaves differently on wall power vs battery: plugged in we can
afford "superior" features (antenna-listening idle animation, the fuller
wake-word set, higher-quality TTS, free motor movement); on battery we trim
to save energy. This module is the *controller* that owns the current power
source and ripples changes out to subscribers.

**Detection is hardware-blocked today** (see STATUS M68): the Pi exposes no
``/sys/class/power_supply`` entry, no ``upower``/``acpi``, and the daemon API
carries no battery/voltage field. So the controller is built around a
**pluggable detector** chain:

    ManualOverrideDetector  →  SysfsPowerDetector  →  (fallback) AC

The manual-override file (set from the WebUI or by an operator) is the de-facto
"detector" until real hardware sensing lands; ``SysfsPowerDetector`` is a
best-effort future hook that returns ``None`` on today's hardware, so the
moment a power-supply sysfs node (or a new detector class) appears it slots in
with zero call-site changes.

The controller writes a file-backed contract (``/tmp/reachy-power-state.json``,
tmpfs) so the WebUI and other processes can read the live source + feature
profile, and notifies in-process **subscribers** on every change (the ripple).

Nothing here touches the motors — consumers (M69 antenna-listening, wake-word
arming, TTS tier) read ``current_profile()`` and gate themselves.
"""

from __future__ import annotations

import enum
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional, Protocol

from ..core.state_paths import persistent_path

log = logging.getLogger("power")


class PowerSource(str, enum.Enum):
    """Where the robot is drawing power from."""

    AC = "ac"            # wall power — "superior" features allowed
    BATTERY = "battery"  # on-battery — trim to save energy


# ---- feature profile -----------------------------------------------------


@dataclass(frozen=True)
class FeatureProfile:
    """Which power-gated features are enabled for a given source.

    Data-driven + tunable: the mapping lives in ``FEATURE_PROFILES`` below so
    a policy change is a one-line edit, not a code change at each consumer.
    ``motor_control`` stays True on battery on purpose — disabling it entirely
    would make the robot inert; only the *extra* power-hungry behaviours drop.
    """

    antenna_listening: bool
    superior_wakeword: bool
    superior_tts: bool
    motor_control: bool


FEATURE_PROFILES: dict[PowerSource, FeatureProfile] = {
    PowerSource.AC: FeatureProfile(
        antenna_listening=True,
        superior_wakeword=True,
        superior_tts=True,
        motor_control=True,
    ),
    PowerSource.BATTERY: FeatureProfile(
        antenna_listening=False,
        superior_wakeword=False,
        superior_tts=False,
        motor_control=True,
    ),
}


def profile_for(source: PowerSource) -> FeatureProfile:
    """The feature profile for a power source (falls back to AC's profile)."""
    return FEATURE_PROFILES.get(source, FEATURE_PROFILES[PowerSource.AC])


# ---- manual override (the de-facto detector until hardware sensing lands) -


# Persistent: an operator's "force battery mode" choice should survive a
# reboot. Values: "ac" | "battery" | "auto" (or missing == auto).
MANUAL_OVERRIDE_FILE: Path = persistent_path(
    "REACHY_POWER_SOURCE_FILE", "power-source"
)

_VALID_OVERRIDES = {"ac", "battery", "auto"}


def read_manual_override() -> Optional[PowerSource]:
    """Read the operator override. Returns a forced source, or None for 'auto'
    (let the detector chain decide) / missing / malformed."""
    try:
        raw = MANUAL_OVERRIDE_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return None
    except Exception:
        log.debug("read_manual_override failed", exc_info=True)
        return None
    if raw == "ac":
        return PowerSource.AC
    if raw == "battery":
        return PowerSource.BATTERY
    return None  # "auto" / "" / garbage


def set_manual_override(value: str) -> None:
    """Persist the operator override. ``value`` in {ac, battery, auto}.

    'auto' clears the forced choice (the detector chain takes over). Written
    atomically (tmp + os.replace) so a concurrent reader never sees a torn
    value.
    """
    v = (value or "").strip().lower()
    if v not in _VALID_OVERRIDES:
        raise ValueError(f"power override must be one of {_VALID_OVERRIDES}, got {value!r}")
    MANUAL_OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MANUAL_OVERRIDE_FILE.with_suffix(MANUAL_OVERRIDE_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, MANUAL_OVERRIDE_FILE)
    log.info("power manual override set to %s", v)


# ---- detectors -----------------------------------------------------------


class PowerDetector(Protocol):
    def detect(self) -> Optional[PowerSource]:
        """Return the detected source, or None if this detector can't tell."""
        ...


class ManualOverrideDetector:
    """Highest-priority detector: an explicit operator override wins."""

    def detect(self) -> Optional[PowerSource]:
        return read_manual_override()


class SysfsPowerDetector:
    """Best-effort Linux power-supply sysfs reader.

    Returns ``None`` on hardware without a ``/sys/class/power_supply/*/online``
    (which is the case on today's Reachy Mini Pi — see STATUS M68). Kept so the
    controller starts honouring real AC/battery sensing the instant such a node
    appears, with no call-site change. ``online == 1`` on a *Mains* supply means
    AC; a *Battery* supply that is discharging means battery.
    """

    def __init__(self, root: str = "/sys/class/power_supply") -> None:
        self.root = Path(root)

    def detect(self) -> Optional[PowerSource]:
        try:
            if not self.root.is_dir():
                return None
            mains_online: Optional[bool] = None
            battery_present = False
            for supply in self.root.iterdir():
                tprop = supply / "type"
                try:
                    stype = tprop.read_text().strip().lower()
                except Exception:
                    continue
                if stype == "mains":
                    online = (supply / "online")
                    try:
                        mains_online = online.read_text().strip() == "1"
                    except Exception:
                        pass
                elif stype == "battery":
                    battery_present = True
            if mains_online is True:
                return PowerSource.AC
            if mains_online is False and battery_present:
                return PowerSource.BATTERY
        except Exception:
            log.debug("SysfsPowerDetector failed", exc_info=True)
        return None


class CompositePowerDetector:
    """Try each detector in order; first non-None wins. Falls back to a default
    (AC: plugged-in is the safe assumption so we don't needlessly cripple a
    bench robot that has no override set and no sysfs)."""

    def __init__(self, detectors, fallback: PowerSource = PowerSource.AC) -> None:
        self.detectors = list(detectors)
        self.fallback = fallback

    def detect(self) -> Optional[PowerSource]:
        for d in self.detectors:
            try:
                src = d.detect()
            except Exception:
                log.debug("detector %r raised", d, exc_info=True)
                src = None
            if src is not None:
                return src
        return self.fallback


def default_detector() -> CompositePowerDetector:
    return CompositePowerDetector([ManualOverrideDetector(), SysfsPowerDetector()])


# ---- controller ----------------------------------------------------------


# Ephemeral runtime contract for the WebUI / other processes (tmpfs).
POWER_STATE_FILE: Path = Path(
    os.environ.get("REACHY_POWER_STATE_FILE", "/tmp/reachy-power-state.json")
)

DEFAULT_POLL_S = float(os.environ.get("REACHY_POWER_POLL_S", "10"))

# subscriber: called with (old_source, new_source, new_profile). old is None on
# the first resolution. Must not raise (the controller swallows + logs).
Subscriber = Callable[[Optional[PowerSource], PowerSource, FeatureProfile], None]


class PowerController:
    """Owns the live power source + ripples changes to subscribers.

    ``tick()`` is the unit of work (testable in isolation with a fake detector);
    ``start()`` drives ticks on a daemon thread. Subscribers registered via
    ``subscribe()`` are notified on every *change* (and once on the first
    resolution). Thread-safe.
    """

    def __init__(
        self,
        detector: Optional[PowerDetector] = None,
        poll_s: float = DEFAULT_POLL_S,
        state_file: Optional[Path] = None,
    ) -> None:
        self.detector = detector or default_detector()
        self.poll_s = poll_s
        self.state_file = state_file or POWER_STATE_FILE
        self._source: Optional[PowerSource] = None
        self._subscribers: list[Subscriber] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---- query ----------------------------------------------------------

    def current_source(self) -> PowerSource:
        with self._lock:
            return self._source if self._source is not None else PowerSource.AC

    def current_profile(self) -> FeatureProfile:
        return profile_for(self.current_source())

    # ---- subscription ---------------------------------------------------

    def subscribe(self, cb: Subscriber, *, fire_now: bool = True) -> None:
        """Register a ripple callback. If ``fire_now`` and we already have a
        resolved source, fire immediately so late subscribers sync up."""
        with self._lock:
            self._subscribers.append(cb)
            src = self._source
        if fire_now and src is not None:
            self._fire_one(cb, None, src)

    def _fire_one(self, cb: Subscriber, old: Optional[PowerSource], new: PowerSource) -> None:
        try:
            cb(old, new, profile_for(new))
        except Exception:
            log.exception("power subscriber %r raised (non-fatal)", cb)

    def _notify(self, old: Optional[PowerSource], new: PowerSource) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for cb in subs:
            self._fire_one(cb, old, new)

    # ---- core tick ------------------------------------------------------

    def tick(self) -> PowerSource:
        """Resolve the source once; on a change, write the contract + ripple."""
        detected = self.detector.detect() or PowerSource.AC
        with self._lock:
            old = self._source
            changed = detected != old
            self._source = detected
        # Always (re)write the contract on the first tick so the file exists for
        # the WebUI even when the source never changes.
        if changed or old is None:
            self._write_contract(detected)
            log.info("power source: %s -> %s", old.value if old else "?", detected.value)
            self._notify(old, detected)
        return detected

    def _write_contract(self, source: PowerSource) -> None:
        payload = {
            "source": source.value,
            "profile": asdict(profile_for(source)),
            "ts": time.time(),
        }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(self.state_file.suffix + f".tmp.{os.getpid()}")
            with open(tmp, "w", encoding="utf-8") as _f:
                _f.write(json.dumps(payload))
                _f.flush()
                os.fsync(_f.fileno())
            os.replace(tmp, self.state_file)
        except Exception:
            log.debug("power _write_contract failed (non-fatal)", exc_info=True)

    # ---- operator override ---------------------------------------------

    def set_override(self, value: str) -> PowerSource:
        """Set the manual override then immediately re-resolve + ripple."""
        set_manual_override(value)
        return self.tick()

    # ---- lifecycle ------------------------------------------------------

    def run_loop(self) -> None:
        log.info("power controller started (poll=%.0fs)", self.poll_s)
        self.tick()
        while not self._stop.is_set():
            self._stop.wait(self.poll_s)
            if self._stop.is_set():
                return
            try:
                self.tick()
            except Exception:
                log.exception("power tick failed (non-fatal)")

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread          # already running — idempotent
        self._stop.clear()               # allow a stop -> start cycle
        t = threading.Thread(target=self.run_loop, name="power-controller", daemon=True)
        self._thread = t
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=self.poll_s + 1.0)


def read_power_state(path: Optional[Path] = None) -> Optional[dict]:
    """Read the file-backed power contract (for the WebUI / other processes).
    Returns the parsed dict, or None if missing/malformed."""
    p = path or POWER_STATE_FILE
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def profile_from_contract(path: Optional[Path] = None) -> FeatureProfile:
    """The feature profile per the file-backed contract (for cross-process
    consumers that don't own a controller). Falls back to AC's profile if the
    contract is missing/malformed — the same safe default the controller uses,
    so a consumer never needlessly cripples itself before the controller's
    first tick."""
    data = read_power_state(path)
    if isinstance(data, dict):
        try:
            return profile_for(PowerSource(data.get("source")))
        except Exception:
            pass
    return profile_for(PowerSource.AC)

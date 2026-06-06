"""One definition per operator-tunable setting — shared by the API and the UI.

Before this, each toggle (antenna, auto-sleep, …) was reimplemented three
times: a bespoke GET/POST endpoint, a bespoke Alpine load/save block in the
Behaviours tab, and ad-hoc validation. This registry collapses that: a setting
is **one** :class:`Setting` entry — a value getter, a validating setter, the
auth tier for writes, and a UI ``fields`` spec the Behaviours tab renders
itself from. The unified ``/config`` API (``routers/config.py``) and the
Behaviours template both read this list, so **adding a new toggle is one entry
here** — no new endpoint, no new template code.

Each setting's *value* is a small JSON dict (e.g. ``{"enabled": true}`` or
``{"enabled": true, "idle_s": 30}``); ``fields`` describes how to render +
validate it.

Settings with a genuinely different model (the timed *quiet mode* window; the
rich ambient-threshold band editor) stay on their own endpoints/panels for now;
this registry covers the plain persistent settings.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

# ---- field + setting descriptors ----------------------------------------


@dataclass(frozen=True)
class Field:
    """A single editable field within a setting (drives the generic UI)."""

    name: str
    type: str                       # "bool" | "number"
    label: str
    min: Optional[float] = None
    step: Optional[float] = None
    # When set, this field is greyed/disabled unless the named bool field is on
    # (e.g. ``idle_s`` is only meaningful while ``enabled`` is true).
    enabled_by: Optional[str] = None


@dataclass(frozen=True)
class Setting:
    """One operator-tunable setting."""

    key: str
    label: str
    help: str
    fields: list[Field]
    get: Callable[[], dict]                      # -> current value dict
    put: Callable[[dict], tuple[bool, str]]      # -> (ok, error_message)
    tier: str = "family"                         # auth tier for writes
    # Pure single-toggle settings save the instant the box is ticked; multi-
    # field settings (a toggle + a number) use an explicit Save button.
    auto_save: bool = False

    def view(self) -> dict:
        """JSON the UI consumes: spec + current value (best-effort)."""
        try:
            value = self.get()
        except Exception:  # noqa: BLE001 — a broken getter must not 500 the page
            value = {}
        return {
            "key": self.key,
            "label": self.label,
            "help": self.help,
            "tier": self.tier,
            "auto_save": self.auto_save,
            "fields": [asdict(f) for f in self.fields],
            "value": value,
        }


# ---- the settings ---------------------------------------------------------


def _antenna_get() -> dict:
    from .. import antenna
    return {"enabled": antenna.enabled()}


def _antenna_put(v: dict) -> tuple[bool, str]:
    from .. import antenna
    try:
        antenna.set_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _autosleep_get() -> dict:
    from .. import autosleep
    enabled, idle_s = autosleep.config()
    return {"enabled": enabled, "idle_s": idle_s}


def _autosleep_put(v: dict) -> tuple[bool, str]:
    from .. import autosleep
    try:
        ok = autosleep.set_config(enabled=bool(v["enabled"]), idle_s=float(v["idle_s"]))
        return (ok, "" if ok else "idle_s must be a positive number")
    except (KeyError, TypeError, ValueError):
        return False, "expected {enabled: bool, idle_s: number > 0}"


def _guard_boot_get() -> dict:
    from ..guard import boot
    return {"enabled": boot.enabled()}


def _guard_boot_put(v: dict) -> tuple[bool, str]:
    from ..guard import boot
    try:
        boot.set_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


REGISTRY: list[Setting] = [
    Setting(
        key="guard_on_boot",
        label="Guard mode on boot",
        help=("When on, the robot automatically enters guard mode shortly after "
              "it powers on: it scans the room (panning to look for people and "
              "animals), captures frames to the gallery, and pauses all its other "
              "movement. Survives a reboot — a sentry for while you're away. "
              "Off by default."),
        fields=[Field("enabled", "bool", "Guard mode on boot")],
        get=_guard_boot_get, put=_guard_boot_put, tier="family", auto_save=True,
    ),
    Setting(
        key="antenna",
        label="Antennas follow noise",
        help=("The antennas rest at 50 % and step up through the noise classes "
              "as the room gets louder (and stand down during a conversation). "
              "Off by default. Tune the class thresholds on the Signals tab."),
        fields=[Field("enabled", "bool", "Antennas follow noise")],
        get=_antenna_get, put=_antenna_put, tier="family", auto_save=True,
    ),
    Setting(
        key="autosleep",
        label="Auto-sleep",
        help=("When on, the robot rests its motors after sitting idle this long. "
              "Off by default — it stays energized on idle. The “go to "
              "sleep” voice command and the dashboard sleep controls still "
              "work either way."),
        fields=[
            Field("enabled", "bool", "Auto-sleep"),
            Field("idle_s", "number", "idle seconds", min=1, step=1, enabled_by="enabled"),
        ],
        get=_autosleep_get, put=_autosleep_put, tier="family", auto_save=False,
    ),
]


# ---- lookup + snapshot ----------------------------------------------------


def by_key(key: str) -> Optional[Setting]:
    """The setting with this key, or None."""
    for s in REGISTRY:
        if s.key == key:
            return s
    return None


def snapshot() -> list[dict]:
    """Every setting (spec + current value) for ``GET /config`` and the UI."""
    return [s.view() for s in REGISTRY]

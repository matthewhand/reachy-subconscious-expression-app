"""One definition per operator-tunable setting — shared by the API and the UI.

Before this, each toggle (antenna, auto-sleep, …) was reimplemented three
times: a bespoke GET/POST endpoint, a bespoke Alpine load/save block in the
Settings page, and ad-hoc validation. This registry collapses that: a setting
is **one** :class:`Setting` entry — a value getter, a validating setter, the
auth tier for writes, and a UI ``fields`` spec the Settings page renders
itself from. The unified ``/config`` API (``routers/config.py``) and the
Settings template both read this list, so **adding a new toggle is one entry
here** — no new endpoint, no new template code.

Each setting's *value* is a small JSON dict (e.g. ``{"enabled": true}`` or
``{"enabled": true, "idle_s": 30}``); ``fields`` describes how to render +
validate it.

Settings with a genuinely different model (the timed *quiet mode* window; the
rich ambient-threshold band editor) stay on their own endpoints/panels for now;
this registry covers the plain persistent settings.

Settings whose persistence is "explicit file overrides a baked-in default"
(the notification-LLM toggles) also set ``clear`` — the reset-to-default hook
behind ``DELETE /config/{key}`` and the generic UI's Reset button. Their
legacy ``/notify/*`` endpoints keep working; both paths read/write the same
files.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional


def as_bool(value: Any) -> bool:
    """Parse a JSON/form bool. ``bool(\"false\")`` is True in Python — never
    use that. Accept real bools plus the usual true/false strings and 0/1."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(int(value))
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes", "on"):
            return True
        if token in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"expected true/false, got {value!r}")


def coerce_fields(
    fields: list["Field"], body: dict
) -> tuple[Optional[dict], str]:
    """Validate ``body`` against declared fields. Returns ``(cleaned, \"\")``
    or ``(None, error)``. Extra keys are left for the setter (some settings
    accept API-only keys that are not on the Settings card)."""
    if not isinstance(body, dict):
        return None, "expected a JSON object"
    cleaned = dict(body)
    for spec in fields:
        if spec.name not in cleaned:
            continue
        raw = cleaned[spec.name]
        if spec.type == "bool":
            try:
                cleaned[spec.name] = as_bool(raw)
            except ValueError as exc:
                return None, str(exc)
        elif spec.type == "number":
            try:
                num = float(raw)
            except (TypeError, ValueError):
                return None, f"{spec.name} must be a number"
            if not math.isfinite(num):
                return None, f"{spec.name} must be a finite number"
            if spec.min is not None and num < spec.min:
                return None, f"{spec.name} must be >= {spec.min}"
            if spec.max is not None and num > spec.max:
                return None, f"{spec.name} must be <= {spec.max}"
            cleaned[spec.name] = num
        elif spec.type == "text":
            if raw is None:
                raw = ""
            if not isinstance(raw, str):
                return None, f"{spec.name} must be text"
            if spec.max_length is not None and len(raw) > spec.max_length:
                return None, f"{spec.name} must be at most {spec.max_length} characters"
        elif spec.type in ("choice", "radio") and spec.options is not None:
            if raw not in spec.options:
                return None, (
                    f"{spec.name} must be one of {list(spec.options)}"
                )
    return cleaned, ""

# ---- field + setting descriptors ----------------------------------------


@dataclass(frozen=True)
class Field:
    """A single editable field within a setting (drives the generic UI)."""

    name: str
    type: str                       # "bool" | "number" | "choice" | "radio" | "text"
    label: str
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    # When set, this field is greyed/disabled unless the named bool field is on
    # (e.g. ``idle_s`` is only meaningful while ``enabled`` is true).
    enabled_by: Optional[str] = None
    # For "choice" / "radio" fields: the allowed values.
    options: Optional[list[str]] = None
    # Radio: visible labels (On-device / LAN / Cloud) and one-line help.
    option_labels: Optional[dict[str, str]] = None
    option_help: Optional[dict[str, str]] = None
    # Greyed/disabled unless every named field holds the given value
    # (e.g. Haru's card fields only while ``mode`` is ``haru``).
    enabled_when: Optional[dict[str, str]] = None
    # Always disabled; the reason is shown beside the control (a capability
    # the selected backend does not have, such as tools on Haru).
    disabled_reason: Optional[str] = None
    # "text" fields: a one-line input (or a textarea when multiline).
    max_length: Optional[int] = None
    placeholder: Optional[str] = None
    multiline: bool = False


# ---- domain sections (M106) -----------------------------------------------
# Each setting belongs to one collapsible domain section on the Settings page.
# The id is the localStorage key + the ``settings-section-<id>`` testid stem;
# Sections provide complete logical high-level bucketing aligned with nav groups;
# every registry entry is assigned (no unassigned, defaults only for new).
# ``order`` fixes the on-page order (lower first); ``label`` is the header.
# Bespoke panels (quiet/night-volume/power/vision-llm) carry the SAME ids in
# the template so they group alongside the registry cards.


@dataclass(frozen=True)
class Section:
    """A collapsible domain grouping on the Settings page."""

    id: str
    label: str
    order: int


SECTIONS: list[Section] = [
    Section("audio", "Audio & voice", 0),
    Section("vision", "Vision & guard", 1),
    Section("behaviour", "Behaviour", 2),
    Section("integrations", "MCP in conversation", 3),
    Section("display", "Display", 4),
]

# Default section for any setting that doesn't name one — the catch-all
# "Behaviour" bucket so a newly-added registry entry still renders.
DEFAULT_SECTION = "behaviour"

_SECTION_IDS = {s.id for s in SECTIONS}


def section_label(section_id: str) -> str:
    """Human header for a section id (falls back to the id itself)."""
    for s in SECTIONS:
        if s.id == section_id:
            return s.label
    return section_id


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
    # When set, the setting can be reset to its baked-in default (the hook
    # deletes the override file; returns True iff something was cleared).
    # Drives ``DELETE /config/{key}`` and the generic UI's Reset button.
    clear: Optional[Callable[[], bool]] = None
    # M106 — the collapsible domain section this setting renders under on the
    # Settings page. Defaults to DEFAULT_SECTION so an unassigned entry still
    # lands somewhere sensible.
    section: str = DEFAULT_SECTION

    def apply(self, body: dict) -> tuple[bool, str]:
        """Coerce + validate against ``fields``, then call ``put``.

        The HTTP /config route uses this so stringified booleans and
        Field.min/max are enforced for every setting, not only the
        setters that happened to check.
        """
        cleaned, err = coerce_fields(self.fields, body if isinstance(body, dict) else {})
        if cleaned is None:
            return False, err
        return self.put(cleaned)

    def view(self) -> dict:
        """JSON the UI consumes: spec + current value (best-effort)."""
        try:
            value = self.get()
        except Exception:  # noqa: BLE001 — a broken getter must not 500 the page
            value = {}
        # An unknown section id (typo) degrades to the default bucket so the
        # card never silently vanishes off the page.
        sec = self.section if self.section in _SECTION_IDS else DEFAULT_SECTION
        return {
            "key": self.key,
            "label": self.label,
            "help": self.help,
            "tier": self.tier,
            "auto_save": self.auto_save,
            "resettable": self.clear is not None,
            "section": sec,
            "fields": [asdict(f) for f in self.fields],
            "value": value,
        }


# ---- the settings ---------------------------------------------------------


def _antenna_get() -> dict:
    from ..behaviours import antenna
    return {"enabled": antenna.enabled()}


def _antenna_put(v: dict) -> tuple[bool, str]:
    from ..behaviours import antenna
    try:
        antenna.set_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _autosleep_get() -> dict:
    from ..behaviours import autosleep
    enabled, idle_s = autosleep.config()
    return {"enabled": enabled, "idle_s": idle_s}


def _autosleep_put(v: dict) -> tuple[bool, str]:
    from ..behaviours import autosleep
    if not isinstance(v, dict) or not v:
        return False, "expected {enabled: bool, idle_s: number > 0}"
    kw: dict = {}
    try:
        if "enabled" in v:
            kw["enabled"] = bool(v["enabled"])
        if "idle_s" in v:
            kw["idle_s"] = float(v["idle_s"])
    except (KeyError, TypeError, ValueError):
        return False, "expected {enabled: bool, idle_s: number > 0}"
    ok = autosleep.set_config(**kw)
    return (ok, "" if ok else "idle_s must be a positive number")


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


def _guard_pan_interval_get() -> dict:
    from ..guard import settings as gs
    return {"seconds": gs.pan_interval_s()}


def _guard_pan_interval_put(v: dict) -> tuple[bool, str]:
    from ..guard import settings as gs
    try:
        return gs.set_settings(pan_interval_s=float(v["seconds"]))
    except (KeyError, TypeError, ValueError):
        return False, "expected {seconds: number}"


def _guard_pan_angle_get() -> dict:
    from ..guard import settings as gs
    return {"degrees": gs.pan_angle_deg()}


def _guard_pan_angle_put(v: dict) -> tuple[bool, str]:
    from ..guard import settings as gs
    try:
        return gs.set_settings(pan_angle_deg=float(v["degrees"]))
    except (KeyError, TypeError, ValueError):
        return False, "expected {degrees: number}"


def _guard_express_get() -> dict:
    from ..guard import settings as gs
    return {
        "enabled": gs.express_on_detection(),
        "emotions": gs.express_emotions(),
        "order": gs.express_order(),
        "choices": list(gs.ALERT_EMOTION_CHOICES),  # the fixed pickable set
    }


def _guard_express_put(v: dict) -> tuple[bool, str]:
    """Accepts any subset of {enabled, emotions, order}.

    Settings exposes the enabled toggle only; emotions/order remain API-writable
    with defaults (full alert pool, random) until optional knobs are added to
    the registry fields list.
    """
    from ..guard import settings as gs
    kw: dict = {}
    if "enabled" in v:
        kw["express_on_detection"] = bool(v["enabled"])
    if "emotions" in v:
        kw["express_emotions"] = v["emotions"]
    if "order" in v:
        kw["express_order"] = v["order"]
    if not kw:
        return False, "expected one of {enabled, emotions, order}"
    return gs.set_settings(**kw)


def _guard_stand_get() -> dict:
    from ..guard import settings as gs
    return {
        "enabled": gs.stand_up_straight(),
        "neutral_head_up": gs.neutral_head_up(),
        "neutral_antenna_angle": gs.neutral_antenna_angle(),
    }


def _guard_stand_put(v: dict) -> tuple[bool, str]:
    """Accepts any subset of {enabled, neutral_head_up, neutral_antenna_angle}."""
    from ..guard import settings as gs
    kw: dict = {}
    if "enabled" in v:
        kw["stand_up_straight"] = bool(v["enabled"])
    if "neutral_head_up" in v:
        kw["neutral_head_up"] = v["neutral_head_up"]
    if "neutral_antenna_angle" in v:
        kw["neutral_antenna_angle"] = v["neutral_antenna_angle"]
    if not kw:
        return False, "expected one of {enabled, neutral_head_up, neutral_antenna_angle}"
    return gs.set_settings(**kw)


def _guard_gallery_rotate_get() -> dict:
    from ..guard import settings as gs
    return {"enabled": gs.gallery_rotate_unidentified()}


def _guard_gallery_rotate_put(v: dict) -> tuple[bool, str]:
    from ..guard import settings as gs
    try:
        return gs.set_settings(gallery_rotate_unidentified=bool(v["enabled"]))
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _guard_recent_count_get() -> dict:
    from ..guard import settings as gs
    return {"count": gs.recent_count()}


def _guard_recent_count_put(v: dict) -> tuple[bool, str]:
    from ..guard import settings as gs
    try:
        return gs.set_settings(recent_count=int(v["count"]))
    except (KeyError, TypeError, ValueError):
        return False, "expected {count: integer}"


def _guard_panorama_mode_get() -> dict:
    from ..guard import settings as gs
    return {"enabled": gs.panorama_mode()}


def _guard_panorama_mode_put(v: dict) -> tuple[bool, str]:
    from ..guard import settings as gs
    try:
        return gs.set_settings(panorama_mode=bool(v["enabled"]))
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _mcp_in_conversation_get() -> dict:
    from ..conscious import conv_mcp_settings
    return {"enabled": conv_mcp_settings.enabled()}


def _mcp_in_conversation_put(v: dict) -> tuple[bool, str]:
    from ..conscious import conv_mcp_settings
    try:
        conv_mcp_settings.set_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _micro_expr_mood_get() -> dict:
    from ..subconscious import micro_expression as me
    return {"enabled": me.mood_aware_enabled()}


def _micro_expr_mood_put(v: dict) -> tuple[bool, str]:
    from ..subconscious import micro_expression as me
    try:
        me.set_mood_aware_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _topbar_thumb_get() -> dict:
    from . import topbar_thumb as tt
    return {"enabled": tt.enabled(), "prefer_cv": tt.prefer_cv()}


def _topbar_thumb_put(v: dict) -> tuple[bool, str]:
    from . import topbar_thumb as tt
    try:
        if not isinstance(v, dict) or not ({"enabled", "prefer_cv"} & set(v)):
            return False, "expected {enabled: bool, prefer_cv: bool}"
        if "enabled" in v:
            tt.set_enabled(bool(v["enabled"]))
        if "prefer_cv" in v:
            tt.set_prefer_cv(bool(v["prefer_cv"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool, prefer_cv: bool}"


def _notify_batch_llm_get() -> dict:
    from ..notifications import batch_summary_llm_active
    return {"enabled": batch_summary_llm_active()}


def _notify_batch_llm_put(v: dict) -> tuple[bool, str]:
    from ..notifications import set_batch_summary_llm
    try:
        set_batch_summary_llm(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _notify_batch_llm_clear() -> bool:
    from ..notifications import clear_batch_summary_llm
    return clear_batch_summary_llm()


def _notify_interpret_get() -> dict:
    from ..notifications import interpret_mode_active
    return {"enabled": interpret_mode_active()}


def _notify_interpret_put(v: dict) -> tuple[bool, str]:
    from ..notifications import set_interpret_mode
    try:
        set_interpret_mode(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _notify_interpret_clear() -> bool:
    from ..notifications import clear_interpret_mode
    return clear_interpret_mode()


def _boot_announce_get() -> dict:
    from ..guardian.boot_announce import active
    return {"enabled": active()}


def _boot_announce_put(v: dict) -> tuple[bool, str]:
    from ..guardian.boot_announce import set_active
    try:
        set_active(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _boot_announce_clear() -> bool:
    from ..guardian.boot_announce import clear
    return clear()


def _notify_intro_pool_get() -> dict:
    from ..notifications import intro_pool_mode_active
    return {"mode": intro_pool_mode_active()}


def _notify_intro_pool_put(v: dict) -> tuple[bool, str]:
    from ..notifications import set_intro_pool_mode
    try:
        set_intro_pool_mode(str(v["mode"]))
        return True, ""
    except KeyError:
        return False, "expected {mode: string}"
    except ValueError as e:
        return False, str(e)


def _notify_intro_pool_clear() -> bool:
    from ..notifications import clear_intro_pool_mode
    return clear_intro_pool_mode()


def _intro_pool_options() -> list[str]:
    from ..notifications import INTRO_POOL_MODES
    return list(INTRO_POOL_MODES)


def _audio_normalize_get() -> dict:
    from ..tts import normalize
    enabled, target = normalize.config()
    return {"enabled": enabled, "target": target}


def _audio_normalize_put(v: dict) -> tuple[bool, str]:
    from ..tts import normalize
    if not isinstance(v, dict) or not v:
        return False, "expected {enabled: bool, target: number in (0, 1]}"
    kw: dict = {}
    try:
        if "enabled" in v:
            kw["enabled"] = bool(v["enabled"])
        if "target" in v:
            kw["target"] = float(v["target"])
    except (KeyError, TypeError, ValueError):
        return False, "expected {enabled: bool, target: number in (0, 1]}"
    ok = normalize.set_config(**kw)
    return (ok, "" if ok else "target must be in (0, 1]")


def _tts_master_get() -> dict:
    from ..tts import gate as tts_gate
    return {"enabled": tts_gate.enabled()}


def _tts_master_put(v: dict) -> tuple[bool, str]:
    from ..tts import gate as tts_gate
    try:
        tts_gate.set_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _slack_unprefixed_get() -> dict:
    from ..integrations import slack
    return {"mode": slack.config().get("slack_unprefixed", "classify")}


def _slack_unprefixed_put(v: dict) -> tuple[bool, str]:
    from ..integrations import slack
    try:
        mode = str(v["mode"]).strip().lower()
    except (KeyError, TypeError, AttributeError):
        return False, "expected {mode: classify|ignore}"
    if mode not in slack.VALID_UNPREFIXED:
        return False, "mode must be classify or ignore"
    slack.set_config(slack_unprefixed=mode)
    return True, ""


def _notify_expression_get() -> dict:
    from ..notifications import notify_expression
    return {"enabled": notify_expression.enabled()}


def _notify_expression_put(v: dict) -> tuple[bool, str]:
    from ..notifications import notify_expression
    try:
        notify_expression.set_enabled(bool(v["enabled"]))
        return True, ""
    except (KeyError, TypeError):
        return False, "expected {enabled: bool}"


def _active_mode_get() -> dict:
    from ..behaviours import active_mode
    cfg = active_mode.config()
    enabled, min_level, presence_grace_s, cooldown_s = cfg[:4]
    dance = cfg[4] if len(cfg) > 4 else True
    d = {"enabled": enabled, "min_level": min_level,
         "presence_grace_s": presence_grace_s, "cooldown_s": cooldown_s}
    d["dance_on_person_detection"] = dance
    return d


def _active_mode_put(v: dict) -> tuple[bool, str]:
    from ..behaviours import active_mode
    if not isinstance(v, dict) or not v:
        return False, ("expected one of {enabled, min_level, presence_grace_s, "
                       "cooldown_s, dance_on_person_detection}")
    kw: dict = {}
    try:
        if "enabled" in v:
            kw["enabled"] = bool(v["enabled"])
        if "min_level" in v:
            kw["min_level"] = str(v["min_level"])
        if "presence_grace_s" in v:
            kw["presence_grace_s"] = float(v["presence_grace_s"])
        if "cooldown_s" in v:
            kw["cooldown_s"] = float(v["cooldown_s"])
        if "dance_on_person_detection" in v:
            kw["dance_on_person_detection"] = bool(v["dance_on_person_detection"])
    except (KeyError, TypeError, ValueError):
        return False, ("expected {enabled: bool, min_level: band, "
                       "presence_grace_s: number>0, cooldown_s: number>=0}")
    ok = active_mode.set_config(**kw)
    return (ok, "" if ok
            else "min_level must be a noise band; presence_grace_s>0; cooldown_s>=0")


def _wave_to_chat_get() -> dict:
    from ..behaviours import wave_to_chat
    return wave_to_chat.config()._asdict()


def _wave_to_chat_put(v: dict) -> tuple[bool, str]:
    from ..behaviours import wave_to_chat
    if not isinstance(v, dict) or not v:
        return False, "expected one of {enabled, cooldown_s, min_waves}"
    kw: dict = {}
    try:
        if "enabled" in v:
            kw["enabled"] = bool(v["enabled"])
        if "cooldown_s" in v:
            kw["cooldown_s"] = float(v["cooldown_s"])
        if "min_waves" in v:
            kw["min_waves"] = int(v["min_waves"])
    except (TypeError, ValueError):
        return False, "expected {enabled: bool, cooldown_s: number>=0, min_waves: 1-6}"
    ok = wave_to_chat.set_config(**kw)
    return (ok, "" if ok else "cooldown_s must be >= 0; min_waves 1-6")


def _active_mode_levels() -> list[str]:
    from ..behaviours.active_mode import NOISE_LEVELS
    return list(NOISE_LEVELS)


def _idle_mode_get() -> dict:
    from ..behaviours import idle_mode
    enabled, sleep_after_s, animate_every_s = idle_mode.config()
    return {"enabled": enabled, "sleep_after_s": sleep_after_s,
            "animate_every_s": animate_every_s}


def _idle_mode_put(v: dict) -> tuple[bool, str]:
    from ..behaviours import idle_mode
    if not isinstance(v, dict) or not v:
        return False, ("expected one of {enabled, sleep_after_s, animate_every_s}")
    cur = _idle_mode_get()
    kw: dict = {}
    try:
        kw["enabled"] = bool(v["enabled"]) if "enabled" in v else cur["enabled"]
        kw["sleep_after_s"] = (float(v["sleep_after_s"]) if "sleep_after_s" in v
                               else cur["sleep_after_s"])
        kw["animate_every_s"] = (float(v["animate_every_s"]) if "animate_every_s" in v
                                 else cur["animate_every_s"])
    except (KeyError, TypeError, ValueError):
        return False, ("expected {enabled: bool, sleep_after_s: number > 0, "
                       "animate_every_s: number > 0}")
    ok = idle_mode.set_config(**kw)
    return (ok, "" if ok else "sleep_after_s and animate_every_s must be > 0")


def _processing_scope_get() -> dict:
    from ..core.processing_scope import current
    from ..expression import think_cue
    view = think_cue.settings_view()
    return {
        "scope": current(),
        "think_cue_device": view["device"],
        "think_cue_lan": view["lan"],
        "think_cue_cloud": view["cloud"],
    }


def _processing_scope_put(v: dict) -> tuple[bool, str]:
    from ..core.processing_scope import SCOPES, set_scope
    from ..expression import think_cue
    if not isinstance(v, dict) or not v:
        return False, "expected {scope} and/or think_cue_device/lan/cloud"
    raw = v.get("scope")
    if raw is not None and raw not in SCOPES:
        return False, "scope must be device, lan, or cloud"
    try:
        if raw in SCOPES:
            set_scope(raw)
        for scope in SCOPES:
            key = f"think_cue_{scope}"
            if key in v and v[key] is not None:
                think_cue.set_mode(str(v[key]), scope)
    except Exception as exc:
        return False, str(exc)
    return True, ""


def _processing_scope_clear() -> bool:
    from ..core import user_settings
    changed = user_settings.clear("processing_scope")
    for key in ("think_cue_device", "think_cue_lan", "think_cue_cloud"):
        changed = user_settings.clear(key) or changed
    return changed


_VOICE_MODES = ["local", "auto", "pipecat_fast", "diarize", "haru"]
_HARU_ONLY = {"mode": "haru"}
_PIPECAT_ERRORS = {
    "adapter": "Reachy’s WebRTC adapter is missing. The app requires its webrtc extra.",
    "configuration": "Pipecat is disabled, missing its server address, or blocked by processing scope.",
    "discovery": "Pipecat did not return a usable pipeline catalog or WebRTC status.",
    "signaling": "Pipecat could not start the voice session.",
    "media": "The WebRTC audio connection could not be established.",
    "timeout": "Pipecat did not become ready in time.",
    "connection": "The Pipecat voice connection was lost.",
    "pipeline_error": "Pipecat reported an error during the conversation.",
    "pipeline_stopped": "Pipecat stopped the conversation after a pipeline error.",
}
_WORKER_VOICE_STATUS = {
    "haru_connecting": "Connecting to Haru.",
    "haru_connected": "Haru connected.",
    "haru_idle": "The separate voice worker is idle. Haru is its primary backend.",
    "haru_blocked": "Haru is unavailable or blocked by the processing scope.",
    "haru_failed": "Haru failed. No fallback connection is active.",
    "fallback_connecting": "Haru failed. Connecting to the private GPT-Live fallback.",
    "fallback_connected": "Haru failed. Private GPT-Live fallback connected.",
    "fallback_failed": "Haru failed. Private GPT-Live fallback could not connect.",
    "fallback_ended": "Haru failed. Private GPT-Live fallback ended.",
    "worker_error": "The separate voice worker could not complete the call.",
}
# Settings-card field -> haru_config key.
_HARU_FIELDS = {
    "haru_language": "language", "haru_name": "name", "haru_persona": "persona",
    "haru_relationship": "relationship", "haru_situation": "situation",
    "haru_backchannel": "backchannel", "haru_eop_bias": "eop_bias",
    "haru_guidance_scale": "guidance_scale", "haru_temperature": "temperature",
    "haru_speak_first": "speak_first",
}


def _voice_backend_fields() -> list[Field]:
    from ..conversation import haru_config as hc
    tools_reason = hc.CAPABILITIES["tools"]["reason"]
    return [
        Field("mode", "radio", "Voice backend", options=list(_VOICE_MODES),
              option_labels={
                  "local": "Local pipeline",
                  "auto": "Auto (Pipecat server)",
                  "pipecat_fast": "Pipecat (LAN)",
                  "diarize": "Speaker-aware",
                  "haru": "Haru-4B speech-to-speech (LAN)",
              },
              option_help={
                  "local": "Wake word, then speech-to-text, Reachy's LLM with tools, "
                           "and text-to-speech (audio.cpp hub / LiteLLM aliases).",
                  "auto": "Use the server’s active pipeline. This takes priority over wake-word backend settings.",
                  "pipecat_fast": "Pipecat voice server; Reachy's persona and tools are sent.",
                  "diarize": "Speaker-aware transcription; stops if the diarizer is down.",
                  "haru": "Full-duplex speech.cpp /v1/dialogue. Listens and speaks at "
                          "once; uses the character card below. No tools.",
              }),
        Field("haru_language", "choice", "Haru language", options=list(hc.LANGUAGES),
              enabled_when=_HARU_ONLY),
        Field("haru_name", "text", "Haru name (empty = Reachy's persona name)",
              max_length=hc.MAX_TEXT, placeholder="Reachy", enabled_when=_HARU_ONLY),
        Field("haru_persona", "text", "Haru persona (character card; empty = Reachy's persona)",
              max_length=hc.MAX_TEXT, multiline=True, enabled_when=_HARU_ONLY),
        Field("haru_relationship", "text", "Haru relationship", max_length=hc.MAX_TEXT,
              enabled_when=_HARU_ONLY),
        Field("haru_situation", "text", "Haru situation", max_length=hc.MAX_TEXT,
              enabled_when=_HARU_ONLY),
        Field("haru_backchannel", "choice", "Backchannels (mm-hm)",
              options=list(hc.BACKCHANNELS), enabled_when=_HARU_ONLY),
        Field("haru_eop_bias", "number", "Turn-taking bias (eop_bias; + speaks sooner)",
              min=-10, max=10, step=0.5, enabled_when=_HARU_ONLY),
        Field("haru_guidance_scale", "number", "Audio guidance (guidance_scale)",
              min=1, max=2, step=0.1, enabled_when=_HARU_ONLY),
        Field("haru_temperature", "number", "Text temperature",
              min=0, max=2, step=0.05, enabled_when=_HARU_ONLY),
        Field("haru_speak_first", "bool", "Haru speaks first", enabled_when=_HARU_ONLY),
        Field("haru_tools", "bool", "Reachy tools", disabled_reason=tools_reason),
    ]


def _voice_backend_get() -> dict:
    from ..conversation import haru_config as hc
    from ..core import live_contracts, user_settings
    mode = user_settings.get("voice_mode")
    cfg = hc.load()
    out: dict = {"mode": mode if mode in _VOICE_MODES else "local"}
    for fname, key in _HARU_FIELDS.items():
        out[fname] = cfg.get(key)
    out["haru_tools"] = False
    snapshot = live_contracts.read_voice_path() or {}
    path = snapshot.get("voice_path")
    if path == "pipecat":
        out["pipeline_catalog"] = snapshot.get("pipeline_catalog")
    error = snapshot.get("pipeline_error")
    if path in ("pipecat", "pipecat_unavailable") and isinstance(error, str):
        out["pipeline_error"] = _PIPECAT_ERRORS.get(error)
    status = snapshot.get("worker_status")
    if isinstance(status, str) and status in _WORKER_VOICE_STATUS:
        out["worker_voice_status"] = _WORKER_VOICE_STATUS[status]
    return out


def _voice_backend_put(v: dict) -> tuple[bool, str]:
    from ..conversation import haru_config as hc
    from ..conversation import voice_mode as vm
    if not isinstance(v, dict) or not v:
        return False, "expected {mode} and/or haru_* fields"
    mode = v.get("mode")
    if mode is not None and mode not in _VOICE_MODES:
        return False, "mode must be one of " + ", ".join(_VOICE_MODES)
    changes = {key: v[fname] for fname, key in _HARU_FIELDS.items() if fname in v}
    try:
        if changes:
            hc.save(changes)
        if mode is not None:
            vm.set_mode(mode)
    except ValueError as exc:
        return False, str(exc)
    return True, ""


REGISTRY: list[Setting] = [
    Setting(
        key="processing_scope",
        label="Processing scope",
        help=("Where speech and chat may run. Each scope has its own thinking "
              "cue (antenna wiggle and optional filler). Cloud stays off by "
              "default — those models start talking right away."),
        fields=[Field(
            "scope", "radio", "Processing scope",
            options=["device", "lan", "cloud"],
            option_labels={
                "device": "On-device",
                "lan": "LAN",
                "cloud": "Cloud",
            },
            option_help={
                "device": "This robot only — no outbound speech or chat calls.",
                "lan": "Robot plus a home-LAN LiteLLM proxy (chat, STT, TTS aliases).",
                "cloud": "Also allow remote models through the usual LiteLLM mix.",
            },
        )],
        get=_processing_scope_get, put=_processing_scope_put,
        clear=_processing_scope_clear,
        tier="family", auto_save=True, section="audio",
    ),
    Setting(
        key="voice_backend",
        label="Voice backend",
        help=("Pick Auto to follow Pipecat’s active pipeline. For manual modes, "
              "the per-wake-word map still takes priority. Changes apply on the next conversation."),
        fields=_voice_backend_fields(),
        get=_voice_backend_get, put=_voice_backend_put,
        tier="family", auto_save=False, section="audio",
    ),
    Setting(
        key="guard_on_boot",
        label="Guard mode on boot",
        help=("When on, the robot automatically enters guard mode shortly after "
              "it powers on: it scans the room (panning to look for people and "
              "animals), captures frames to the gallery, and pauses all its other "
              "movement. Survives a reboot — a sentry for while you're away. "
              "Off by default; applies at next power-on "
              "(switching off returns boot mode to the Statue default)."),
        fields=[Field("enabled", "bool", "Guard mode on boot")],
        get=_guard_boot_get, put=_guard_boot_put, tier="family", auto_save=True,
        section="vision",
    ),
    Setting(
        key="guard_pan_interval",
        label="Pause between pans",
        help=("The actual pause the guard patrol waits between pans (seconds) — "
              "its base sweep cadence. Higher = a slower, calmer watch. Very low "
              "values mean near-constant motion, which tends to make the head dip "
              "over time. Default 60s."),
        fields=[Field("seconds", "number", "seconds between pans", min=0, step=5)],
        get=_guard_pan_interval_get, put=_guard_pan_interval_put,
        tier="family", auto_save=False, section="vision",
    ),
    Setting(
        key="guard_pan_angle",
        label="Pan angle",
        help=("How far the patrol rotates each side of centre, in degrees. "
              "Larger = a wider sweep of the room. Default 34°."),
        fields=[Field("degrees", "number", "degrees each side", min=1, max=90, step=5)],
        get=_guard_pan_angle_get, put=_guard_pan_angle_put,
        tier="family", auto_save=False, section="vision",
    ),
    Setting(
        key="guard_express",
        label="Express on person detection",
        help=("When on, the robot plays an expressive emotion the moment it "
              "identifies a person or animal (in addition to announcing and "
              "head-tracking them). This toggle turns that reaction on or off; "
              "by default the full alert-emotion pool is used in random order. "
              "On by default."),
        fields=[Field("enabled", "bool", "Express on person detection")],
        get=_guard_express_get, put=_guard_express_put,
        tier="family", auto_save=True, section="vision",
    ),
    Setting(
        key="guard_stand_up_straight",
        label="Stand up straight at centre",
        help=("When on, each time the patrol's sweep crosses centre the robot "
              "first squares itself to a clean neutral posture — head up, "
              "antennas raised slightly, facing forward — before any further "
              "movement, so it keeps standing up straight through a long watch. "
              "On by default."),
        fields=[
            Field("enabled", "bool", "Stand up straight at centre"),
            Field("neutral_head_up", "number", "head pitch (° up, 0=level)",
                  min=-30, max=30, step=1, enabled_by="enabled"),
            Field("neutral_antenna_angle", "number", "antenna splay (rad)",
                  min=0, max=2.0, step=0.05, enabled_by="enabled"),
        ],
        get=_guard_stand_get, put=_guard_stand_put,
        tier="family", auto_save=False, section="vision",
    ),
    Setting(
        key="guard_gallery_rotate_unidentified",
        label="Rotate out unidentified frames",
        help=("When on, the guard gallery rotates out (deletes) older frames in "
              "which computer vision identified nothing — keeping the most recent "
              "few regardless — so the archive fills with frames that actually "
              "saw something. On by default."),
        fields=[Field("enabled", "bool", "Rotate out unidentified frames")],
        get=_guard_gallery_rotate_get, put=_guard_gallery_rotate_put,
        tier="family", auto_save=True, section="vision",
    ),
    Setting(
        key="guard_recent_count",
        label="Recent strip count",
        help=("How many most-recent frames the live Guard dual-thumb strip "
              "considers for \"latest\" selection. Pure display knob — does not "
              "change retention. Full history: Settings → Vision → Guard event "
              "gallery. Default 5; 1..50."),
        fields=[Field("count", "number", "recent thumbnails", min=1, step=1)],
        get=_guard_recent_count_get, put=_guard_recent_count_put,
        tier="family", auto_save=False, section="vision",
    ),
    Setting(
        key="guard_panorama_mode",
        label="Panorama gallery mode (M109)",
        help=("Legacy preference for panorama-first gallery layout. Live Guard "
              "keeps dual thumbs only; open Settings → Vision & guard → Guard "
              "event gallery for stitch panorama + session list + pin. Off by "
              "default. Does not change retention."),
        fields=[Field("enabled", "bool", "Panorama gallery mode")],
        get=_guard_panorama_mode_get, put=_guard_panorama_mode_put,
        tier="family", auto_save=True, section="vision",
    ),
    Setting(
        key="antenna",
        label="Antennas follow noise",
        help=("Idle noise-follow animation only. Off by default. Emotion, "
              "wake, guard and move writes use a separate default-on flag "
              "and are not gated by this toggle. Class thresholds are "
              "API-only (GET/POST /ambient_noise/thresholds)."),
        fields=[Field("enabled", "bool", "Antennas follow noise")],
        get=_antenna_get, put=_antenna_put, tier="family", auto_save=True,
        section="audio",
    ),
    Setting(
        key="slack_unprefixed",
        label="Slack unprefixed messages",
        help=("What to do with monitored Slack messages that do not start "
              "with NOTIFICATION: (case-insensitive). classify (default) is "
              "today's behaviour: enqueue them and let the notification LLM "
              "decide whether they are worth announcing. ignore drops them. "
              "A leading NOTIFICATION: is always announced (prefix stripped), "
              "still respecting quiet hours, snooze, sleep and no-audio-while-"
              "asleep."),
        fields=[Field("mode", "choice", "unprefixed messages",
                      options=["classify", "ignore"])],
        get=_slack_unprefixed_get, put=_slack_unprefixed_put,
        tier="family", auto_save=True, section="integrations",
    ),
    Setting(
        key="mcp_in_conversation",
        label="MCP tools in conversation (M97)",
        help=("When on (default), the enabled MCP bridges (e.g. Home Assistant) "
              "are surfaced to the live voice conversation as callable tools, so "
              "the voice model can actuate your home mid-conversation — read "
              "state and call services (turn on a light, set the thermostat, "
              "lock a door). Only bridges you've enabled on the Integrations tab "
              "are exposed, and each bridge's tool whitelist still applies. Turn "
              "off to keep the voice conversation read-only / chat-only — the "
              "bridges stay enabled for the rest of the app, just not reachable "
              "by the voice model. Takes effect on the next conversation."),
        fields=[Field("enabled", "bool", "MCP tools in conversation")],
        get=_mcp_in_conversation_get, put=_mcp_in_conversation_put,
        tier="family", auto_save=True, section="integrations",
    ),
    Setting(
        key="micro_expr_mood",
        label="Mood-aware micro-expressions (M27)",
        help=("When on, the small \"I'm-listening\" micro-expressions fired "
              "during a quiet conversation stretch (M87) are drawn from the "
              "live mood's primitive pool (recency-weighted, M66) instead of "
              "the fixed uh_huh_tilt/simple_nod/side_glance_flick rotation — "
              "the body starts to feel its mood. Off by default: the rotation "
              "is the hand-picked M87 behaviour. Any mood read problem falls "
              "back to the rotation."),
        fields=[Field("enabled", "bool", "Mood-aware micro-expressions")],
        get=_micro_expr_mood_get, put=_micro_expr_mood_put,
        tier="family", auto_save=True, section="behaviour",
    ),
    Setting(
        key="topbar_thumb",
        label="Top-bar capture thumbnail (M94)",
        help=("When on (default), the top bar on every page shows the most "
              "recent guard-camera capture as a small thumbnail (click "
              "through to the Settings gallery / Guard mode capture strip). "
              "\"Prefer CV detections\" "
              "(also default on) picks the newest capture in which computer "
              "vision identified something over the plain newest frame, "
              "falling back to newest when nothing was identified. Same "
              "privacy rules as the gallery itself — no new camera surface."),
        fields=[Field("enabled", "bool", "Show capture thumbnail"),
                Field("prefer_cv", "bool", "Prefer CV detections",
                      enabled_by="enabled")],
        get=_topbar_thumb_get, put=_topbar_thumb_put,
        tier="family", auto_save=True, section="display",
    ),
    Setting(
        key="notify_batch_summary_llm",
        label="LLM-summarised batch (M20.9)",
        help=("When on (default), the quiet-mode expiry batch is one "
              "natural-sounding sentence generated by the expression LLM "
              "instead of the rule-based \"You have N notifications: …\" "
              "concat. Falls back to the rule-based string on any LLM "
              "failure. Reset returns to the built-in default (on)."),
        fields=[Field("enabled", "bool", "LLM batch summary")],
        get=_notify_batch_llm_get, put=_notify_batch_llm_put,
        clear=_notify_batch_llm_clear, tier="family", auto_save=True,
        section="behaviour",
    ),
    Setting(
        key="notify_interpret_mode",
        label="LLM brief mode (M20.12)",
        help=("When on (default), each notification is rephrased by the "
              "expression LLM into a shorter spoken version (≤140 chars), "
              "replacing any sender-provided announcement so brevity wins. "
              "Falls back to the original on any LLM failure. Reset returns "
              "to the built-in default (on)."),
        fields=[Field("enabled", "bool", "LLM brief mode")],
        get=_notify_interpret_get, put=_notify_interpret_put,
        clear=_notify_interpret_clear, tier="family", auto_save=True,
        section="behaviour",
    ),
    Setting(
        key="boot_announce",
        label="Boot capability announcement",
        help=("When on, Reachy speaks its full wake-word / capability list "
              "on every restart. Default OFF — the robot boots quietly. "
              "Turn on temporarily to hear the current capability summary, "
              "then turn off again."),
        fields=[Field("enabled", "bool", "Announce capabilities on boot")],
        get=_boot_announce_get, put=_boot_announce_put,
        clear=_boot_announce_clear, tier="family", auto_save=True,
        section="behaviour",
    ),
    Setting(
        key="notify_intro_pool",
        label="Intro attention pool (M20.10)",
        help=("Body language fires BEFORE the espeak intro line — Reachy "
              "\"perks up\" first. fixed: always thoughtful1. by_source "
              "(default): sender-shaped — ha:→curious, agent:→attentive, etc. "
              "random_pool: random from the union of all pools. Reset returns "
              "to the built-in default."),
        fields=[Field("mode", "choice", "wind-up primitive choice",
                      options=_intro_pool_options())],
        get=_notify_intro_pool_get, put=_notify_intro_pool_put,
        clear=_notify_intro_pool_clear, tier="family", auto_save=True,
        section="behaviour",
    ),
    Setting(
        key="tts_enabled",
        label="Announcement TTS (WIP)",
        help=("Master switch for subconscious announcement speech (notifications, "
              "guard enter/exit, boot lines, voice preview). OFF by default — "
              "WIP: these engines/voices do not match the conversation agent's "
              "realtime voice, so enabling them makes the robot sound like two "
              "different characters. Conversation-agent speech is unaffected. "
              "Takes effect on the next utterance, no restart."),
        fields=[Field("enabled", "bool", "Announcement TTS (WIP)")],
        get=_tts_master_get, put=_tts_master_put,
        tier="family", auto_save=True, section="audio",
    ),
    Setting(
        key="audio_normalize",
        label="Normalize TTS loudness",
        help=("When on, every spoken clip is peak-normalized just before "
              "playback so quiet engines/voices (e.g. supertonic, which comes "
              "out a quarter as loud as piper) are brought up to a consistent "
              "level. Off by default — playback loudness is unchanged. Target "
              "is the peak as a fraction of full-scale (0.95 leaves headroom). "
              "Takes effect on the next utterance, no restart. Only applies "
              "when Announcement TTS is on."),
        fields=[
            Field("enabled", "bool", "Normalize TTS loudness"),
            Field("target", "number", "peak target (0.05–1)", min=0.05, max=1, step=0.05,
                  enabled_by="enabled"),
        ],
        get=_audio_normalize_get, put=_audio_normalize_put,
        tier="family", auto_save=False, section="audio",
    ),
    Setting(
        key="notify_expression",
        label="Notification gestures",
        help=("When on (default), a notification plays its body gesture along "
              "with the spoken line. Turn off for a quieter, speech-only mode: "
              "notifications still speak (and still store their content for the "
              "next conversation) but drop the gesture. Takes effect on the "
              "next notification, no restart."),
        fields=[Field("enabled", "bool", "Notification gestures")],
        get=_notify_expression_get, put=_notify_expression_put,
        tier="family", auto_save=True, section="behaviour",
    ),
    Setting(
        key="active_mode",
        label="Self-engage on noise (not the Active tab)",
        help=("Separate from Operating Mode → Active. When on, while the robot "
              "is awake-but-idle it starts a conversation on its own — no wake "
              "word — the instant room noise breaches up into a higher band "
              "(someone spoke), marking entry with a chime. It then uses the "
              "webcam to look for a person: if it sees no one for the grace "
              "window, the noise was spurious, so it ends the conversation, turns "
              "the camera off, and waits out a cooldown before re-engaging. OFF by "
              "default (it listens + talks unprompted, and the camera comes on "
              "after a trigger). 'min_level' is the lowest band a breach must "
              "reach to fire."),
        fields=[
            Field("enabled", "bool", "Self-engage on noise"),
            Field("min_level", "choice", "trigger at band",
                  options=_active_mode_levels(), enabled_by="enabled"),
            Field("presence_grace_s", "number", "exit if no one seen for (s)",
                  min=1, step=30, enabled_by="enabled"),
            Field("cooldown_s", "number", "cooldown after a false start (s)",
                  min=0, step=5, enabled_by="enabled"),
            Field("dance_on_person_detection", "bool", "Dance when a person is seen",
                  enabled_by="enabled"),
        ],
        get=_active_mode_get, put=_active_mode_put,
        tier="family", auto_save=False, section="behaviour",
    ),
    Setting(
        key="wave_to_chat",
        label="Wave to chat",
        help=("When on (default), while the robot is awake and idle in Active "
              "mode it watches the camera for someone waving (hand above the "
              "shoulder, swinging side to side). A wave makes it wave back with "
              "a greeting and start a conversation, like saying its wake word. "
              "Never runs in Sleep, Guard or mid-chat. 'cooldown' blocks a "
              "re-trigger after a wave and after a chat ends (so a goodbye wave "
              "doesn't restart it). 'waves needed' is how many side-to-side "
              "direction changes count as a wave. Needs yolov8n-pose.pt on the "
              "robot; read live, no restart."),
        fields=[
            Field("enabled", "bool", "Wave to chat"),
            Field("cooldown_s", "number", "cooldown (s)",
                  min=0, step=5, enabled_by="enabled"),
            Field("min_waves", "number", "waves needed",
                  min=1, max=6, step=1, enabled_by="enabled"),
        ],
        get=_wave_to_chat_get, put=_wave_to_chat_put,
        tier="family", auto_save=False, section="behaviour",
    ),
    Setting(
        key="idle_mode",
        label="Idle mode",
        help=("When on (default), instead of sitting awake forever the robot "
              "enters idle mode once a conversation lulls: it keeps the "
              "wake-word armed and plays a calm \"still alive\" animation every "
              "so often (default 1 h), then after a longer stretch of "
              "continuous idling (default 15 min) it rests its motors (a real "
              "sleep). A wake-word resumes the conversation at any point. Read "
              "live — a change takes effect without a restart."),
        fields=[
            Field("enabled", "bool", "Idle mode"),
            Field("sleep_after_s", "number", "sleep after idle (s)",
                  min=1, step=30, enabled_by="enabled"),
            Field("animate_every_s", "number", "animate every (s)",
                  min=1, step=5, enabled_by="enabled"),
        ],
        get=_idle_mode_get, put=_idle_mode_put,
        tier="family", auto_save=False, section="behaviour",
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
        section="behaviour",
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

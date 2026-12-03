"""Voice self-configuration tools for the conversation model (issue #65).

Goal: Reachy can configure itself by talk alone; the web UI is optional.

Existing voice surface (audited): ``audio_control`` (volume + SFX),
``silence`` (mute), ``go_to_sleep`` (thin alias of ``set_mode`` sleep /
sleep_lock), ``enter_guard``, ``describe_current_expression`` (read-only
body state). Missing, added here:

==========================  ====================================================
tool                        what it changes
==========================  ====================================================
``unlock_sleep``            clears the sleep lock (``sleep_unlock`` verb)
``set_idle_rest_time``      seconds idle in Statue before the motors rest
``set_idle_sleep_time``     seconds idle before auto-Sleep
``set_noise_wake_return_time`` seconds after a noise wake before silent sleep
``set_no_person_aggressive_time`` seconds with nobody in view before the
                            aggressive (noise-wake) return-to-sleep timer
``set_noise_wake``          noise-wakes-Statue on/off and its sensitivity
``set_wake_listening``      wake words on/off (off persists across reboots only
                            when set here; Reachy must say so aloud)
``set_wake_words``          which wake-word models are armed (issue #111)
``set_volume_preference``   preferred speaker level (applied now + on wake)
``set_processing_scope``    device / lan / cloud — where speech and chat run
``set_think_cue``           thinking cue per processing scope
``set_voice_mode``          local / pipecat_fast / diarize / haru voice path
``report_settings``         reads every setting back (read-only)
``sleep_quiet``             read or set the Sleep (quiet) window (issue #123)
``quiet_hours``             alias of ``sleep_quiet``
``set_mode`` / ``get_mode`` rest/sleep switch + read-back (issue #96)
==========================  ====================================================

Every tool returns ``{"ok": bool, "say": "<sentence to speak>"}``; the model is
told to confirm aloud. Values are validated + clamped by
``core.user_settings`` (the documented allow-list) and persisted to the user
settings JSON on the robot (never ``.env``, never committed). There is NO tool,
and no allow-list key, for credentials, API keys, Wi-Fi/network, URLs or
provider settings.

Installed at the same loose seam as the other conv tools: injected into conv's
two registry globals for the session and restored afterwards.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from ..core import user_settings

log = logging.getLogger("conscious.conv_settings")

TOOL_NAMES = ("unlock_sleep", "set_idle_rest_time", "set_idle_sleep_time",
              "set_noise_wake_return_time", "set_no_person_aggressive_time",
              "set_noise_wake",
              "set_wake_listening", "set_wake_words",
              "set_volume_preference", "set_processing_scope",
              "set_think_cue", "set_voice_mode", "report_settings", "sleep_quiet",
              "quiet_hours", "set_mode", "get_mode")

_CONFIRM = " Confirm the change to the user aloud in one short sentence."


def _fmt_seconds(s: float) -> str:
    s = float(s)
    if s >= 120 and abs(s / 60 - round(s / 60)) < 0.05:
        return f"{int(round(s / 60))} minutes"
    if s == 60:
        return "1 minute"
    return f"{int(round(s))} seconds"


def _to_seconds(args: Dict[str, Any]) -> float:
    """Accept ``seconds`` and/or ``minutes`` (the model picks either)."""
    total = 0.0
    found = False
    for k, mult in (("seconds", 1.0), ("minutes", 60.0)):
        v = args.get(k)
        if v is not None:
            total += float(v) * mult
            found = True
    if not found:
        raise user_settings.SettingError("Tell me how many seconds or minutes.")
    return total


class _Tool:
    name = ""
    description = ""
    parameters_schema: Dict[str, Any] = {"type": "object", "properties": {},
                                         "required": []}

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema}

    def run(self, **kw: Any) -> Dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        try:
            return self.run(**kwargs)
        except user_settings.SettingError as exc:
            return {"ok": False, "say": str(exc)}
        except Exception:
            log.exception("%s failed", self.name)
            return {"ok": False, "say": "Sorry, I couldn't change that."}


class UnlockSleepTool(_Tool):
    name = "unlock_sleep"
    description = ("Clear the sleep lock so the wake word works again while "
                   "asleep. Use when the user says 'unlock sleep'." + _CONFIRM)

    def __init__(self, signal: Optional[Callable[[], bool]] = None) -> None:
        self._signal = signal or self._default_signal

    @staticmethod
    def _default_signal() -> bool:
        from ..core import live_contracts
        return live_contracts.write_guardian_request(
            live_contracts.VERB_SLEEP_UNLOCK)

    def run(self, **kw: Any) -> Dict[str, Any]:
        ok = bool(self._signal())
        return {"ok": ok, "say": ("Sleep lock cleared. The wake word works "
                                  "again when I'm asleep." if ok else
                                  "I couldn't clear the sleep lock.")}


class SetIdleRestTimeTool(_Tool):
    name = "set_idle_rest_time"
    description = ("Set how long Reachy stands idle in Statue before resting "
                   "its motors (torque off; it keeps listening). 5 seconds to "
                   "1 hour." + _CONFIRM)
    parameters_schema = {"type": "object", "properties": {
        "seconds": {"type": "number", "description": "Idle seconds."},
        "minutes": {"type": "number", "description": "Idle minutes."}},
        "required": []}

    def run(self, **kw: Any) -> Dict[str, Any]:
        v = user_settings.set_value("statue_rest_s", _to_seconds(kw))
        return {"ok": True, "statue_rest_s": v,
                "say": f"Okay, I'll rest my motors after {_fmt_seconds(v)} "
                       "of standing idle."}


class SetIdleSleepTimeTool(_Tool):
    name = "set_idle_sleep_time"
    description = ("Set how long Reachy stays idle before going to sleep "
                   "(motors off, still listening). 1 minute to 24 hours."
                   + _CONFIRM)
    parameters_schema = SetIdleRestTimeTool.parameters_schema

    def run(self, **kw: Any) -> Dict[str, Any]:
        v = user_settings.set_value("idle_sleep_s", _to_seconds(kw))
        return {"ok": True, "idle_sleep_s": v,
                "say": f"Okay, I'll go to sleep after {_fmt_seconds(v)} idle."}


class SetNoiseWakeReturnTimeTool(_Tool):
    name = "set_noise_wake_return_time"
    description = ("Set how long Reachy stays awake after a random-noise "
                   "wake before going back to sleep if nobody talks. "
                   "15 seconds to 10 minutes. Wake-word and explicit Wake "
                   "still use the longer idle sleep time." + _CONFIRM)
    parameters_schema = SetIdleRestTimeTool.parameters_schema

    def run(self, **kw: Any) -> Dict[str, Any]:
        v = user_settings.set_value("noise_wake_return_s", _to_seconds(kw))
        return {"ok": True, "noise_wake_return_s": v,
                "say": f"Okay, after a noise wake I'll go back to sleep "
                       f"in {_fmt_seconds(v)} if nobody talks."}


class SetNoPersonAggressiveTimeTool(_Tool):
    name = "set_no_person_aggressive_time"
    description = ("Set how long Reachy waits with nobody in the camera "
                   "before using the short return-to-sleep timer, even "
                   "after a wake word. 15 seconds to 30 minutes."
                   + _CONFIRM)
    parameters_schema = SetIdleRestTimeTool.parameters_schema

    def run(self, **kw: Any) -> Dict[str, Any]:
        v = user_settings.set_value("no_person_aggressive_s", _to_seconds(kw))
        return {"ok": True, "no_person_aggressive_s": v,
                "say": f"Okay, if I don't see anyone for {_fmt_seconds(v)} "
                       f"I'll use the short sleep timer."}


class SetNoiseWakeTool(_Tool):
    name = "set_noise_wake"
    description = ("Turn 'noise wakes statue' on or off and/or set its "
                   "sensitivity (low, normal, high). When on, a sustained sound "
                   "brings a sleeping robot to a resting statue (never starts a "
                   "chat)." + _CONFIRM)
    parameters_schema = {"type": "object", "properties": {
        "enabled": {"type": "boolean"},
        "sensitivity": {"type": "string", "enum": ["low", "normal", "high"]}},
        "required": []}

    def run(self, **kw: Any) -> Dict[str, Any]:
        if kw.get("enabled") is None and kw.get("sensitivity") is None:
            raise user_settings.SettingError(
                "Do you want noise wake on or off, or a different sensitivity?")
        parts: List[str] = []
        out: Dict[str, Any] = {"ok": True}
        if kw.get("enabled") is not None:
            v = user_settings.set_value("noise_wake_enabled", kw["enabled"])
            out["noise_wake_enabled"] = v
            parts.append("Noise wake is on." if v else "Noise wake is off.")
        if kw.get("sensitivity") is not None:
            v = user_settings.set_value("noise_wake_sensitivity",
                                        kw["sensitivity"])
            out["noise_wake_sensitivity"] = v
            parts.append(f"Noise sensitivity is {v}.")
        out["say"] = " ".join(parts)
        return out


class SetWakeListeningTool(_Tool):
    name = "set_wake_listening"
    description = ("Turn wake-word listening on or off. Wake words are ON by "
                   "default at every boot; turning them OFF here is the ONLY "
                   "way they stay off after a reboot, so you MUST say aloud "
                   "that wake words are off and stay off until the user tells "
                   "you to listen again. Never turn them off unless the user "
                   "clearly asks." + _CONFIRM)
    parameters_schema = {"type": "object", "properties": {
        "enabled": {"type": "boolean",
                    "description": "true = listen for wake words."}},
        "required": ["enabled"]}

    def run(self, **kw: Any) -> Dict[str, Any]:
        if kw.get("enabled") is None:
            raise user_settings.SettingError(
                "Should I listen for wake words, or stop?")
        from ..behaviours import listening
        on = user_settings.coerce("noise_wake_enabled", kw["enabled"])
        where = listening.set_persistent(on, source="voice")
        if on:
            return {"ok": True, "wake_listening": True,
                    "say": "Wake words are on. I'm listening again."}
        later = " once this chat ends" if where == "after_chat" else ""
        return {"ok": True, "wake_listening": False,
                "say": ("Wake words are now OFF" + later + " and they stay "
                        "off, even after a reboot, until you tell me to "
                        "listen for wake words again.")}


class SetWakeWordsTool(_Tool):
    name = "set_wake_words"
    description = ("Set which wake words Reachy listens for. Pass a comma-"
                   "separated list of model ids such as okay_nabu or "
                   "okay_nabu,alexa. Default is okay_nabu only." + _CONFIRM)
    parameters_schema = {"type": "object", "properties": {
        "words": {"type": "string",
                  "description": "Comma-separated wake-word model ids."}},
        "required": ["words"]}

    def run(self, **kw: Any) -> Dict[str, Any]:
        raw = kw.get("words")
        if raw is None:
            raise user_settings.SettingError(
                "Which wake words should I listen for?")
        v = user_settings.set_value("wake_words", raw)
        spoken = v.replace("_", " ").replace(",", ", ")
        return {"ok": True, "wake_words": v,
                "say": f"Okay, I'll listen for {spoken}."}


class SetVolumePreferenceTool(_Tool):
    name = "set_volume_preference"
    description = ("Set the preferred speaker volume (5 to 100 percent): "
                   "applied now and restored whenever Reachy wakes. For a "
                   "temporary change use audio_control instead." + _CONFIRM)
    parameters_schema = {"type": "object", "properties": {
        "percent": {"type": "integer", "minimum": 5, "maximum": 100}},
        "required": ["percent"]}

    def __init__(self, apply: Optional[Callable[[int], Any]] = None) -> None:
        self._apply = apply or self._default_apply

    @staticmethod
    def _default_apply(pct: int) -> Any:
        from ..expression import animation_audio
        return animation_audio.set_playback_volume(pct)

    def run(self, **kw: Any) -> Dict[str, Any]:
        if kw.get("percent") is None:
            raise user_settings.SettingError("What volume, from 5 to 100?")
        v = user_settings.set_value("volume_pct", kw["percent"])
        try:
            self._apply(v)
        except Exception:
            log.debug("applying volume now failed (preference saved)",
                      exc_info=True)
        return {"ok": True, "volume_pct": v,
                "say": f"Okay, my volume is {v} percent."}


class SetProcessingScopeTool(_Tool):
    name = "set_processing_scope"
    description = (
        "Set where Reachy does speech and chat: device (this robot only), "
        "lan (this robot plus home-LAN services), or cloud (including "
        "remote models). Use when the user asks to stay fully local, use "
        "only the home LAN, or allow remote models. "
        "Not a host or credential."
        + _CONFIRM
    )
    parameters_schema = {"type": "object", "properties": {
        "scope": {"type": "string", "enum": ["device", "lan", "cloud"],
                  "description": "device, lan, or cloud."}},
        "required": ["scope"]}

    def run(self, **kw: Any) -> Dict[str, Any]:
        raw = kw.get("scope")
        if raw in (None, ""):
            raise user_settings.SettingError(
                "Choose device, lan, or cloud.")
        from ..core.processing_scope import set_scope
        v = set_scope(raw)
        spoken = {"device": "this robot only",
                  "lan": "this robot and home LAN services",
                  "cloud": "the usual mix, including remote models"}[v]
        return {"ok": True, "processing_scope": v,
                "say": f"Okay, I'll run {spoken}."}


class SetThinkCueTool(_Tool):
    name = "set_think_cue"
    description = (
        "Set the thinking cue for a processing scope: off, motion, or "
        "motion+sound. Scope is device (on-board), lan, or cloud. Omit "
        "scope to change the current live scope. The cue is a small "
        "antenna wiggle and optional filler sound while Reachy works on "
        "the user's words."
        + _CONFIRM
    )
    parameters_schema = {"type": "object", "properties": {
        "mode": {"type": "string",
                 "enum": ["off", "motion", "motion+sound"],
                 "description": "off, motion, or motion+sound."},
        "scope": {"type": "string",
                  "enum": ["device", "lan", "cloud", "current"],
                  "description": "Which processing scope. Defaults to current."}},
        "required": ["mode"]}

    def run(self, **kw: Any) -> Dict[str, Any]:
        from ..core import processing_scope
        from ..expression import think_cue
        mode = kw.get("mode")
        if mode is None:
            raise user_settings.SettingError(
                "Choose off, motion, or motion plus sound.")
        sc = processing_scope.normalize(kw.get("scope")) or processing_scope.current()
        v = think_cue.set_mode(mode, sc)
        spoken = {"off": "off", "motion": "motion only",
                  "motion+sound": "motion and sound"}[v]
        return {"ok": True, "think_cue": v, "scope": sc,
                "say": f"Okay, the {sc} thinking cue is {spoken}."}


class SetVoiceModeTool(_Tool):
    name = "set_voice_mode"
    description = (
        "Set how Reachy talks after a wake word. Pick exactly one value "
        "from the enum — do not invent a mode from their wording. "
        "local: the usual wake-word voice (default). "
        "auto: use the configured Pipecat server's active pipeline. "
        "pipecat_fast: wake word, then the fast AI voice path. "
        "diarize: speaker-aware mode that requires the configured "
        "diarization backend; if that backend is missing Reachy says so "
        "and will not fall back to ordinary transcription. "
        "haru: Haru-4B speech-to-speech on the LAN (no tools)."
        + _CONFIRM
    )
    parameters_schema = {"type": "object", "properties": {
        "mode": {"type": "string",
                 "enum": ["local", "auto", "pipecat_fast", "diarize", "haru"],
                 "description": (
                     "local = usual voice; auto = Pipecat active pipeline; pipecat_fast = fast AI path; "
                     "diarize = speaker-aware, fail visible if down; "
                     "haru = Haru-4B speech-to-speech, no tools."
                 )}},
        "required": ["mode"]}

    def run(self, **kw: Any) -> Dict[str, Any]:
        raw = kw.get("mode")
        if raw in (None, ""):
            raise user_settings.SettingError(
                "Choose local, auto, pipecat_fast, diarize, or haru.")
        from ..conversation.voice_mode import set_mode
        v = set_mode(raw)
        spoken = {
            "local": "the usual voice",
            "auto": "the Pipecat server's active pipeline",
            "pipecat_fast": "the fast voice path after a wake word",
            "diarize": "speaker-aware mode. If diarization is unavailable "
                       "I'll say so and stop",
            "haru": "Haru, the speech-to-speech voice. I can't use my "
                    "tools there",
        }[v]
        return {"ok": True, "voice_mode": v,
                "say": f"Okay, I'll use {spoken}."}


class SleepQuietTool(_Tool):
    name = "sleep_quiet"
    description = (
        "Read or set Reachy's Sleep (quiet) window — the night-volume "
        "schedule stored in the same place as the Schedule page and "
        "Settings. When the window starts, Reachy goes to Sleep with the "
        "scheduled lock (silent, after chat or idle). Speaker volume is "
        "capped for the window. When it ends the lock clears and Reachy "
        "stays asleep until a normal wake. Omit every argument to read "
        "the current start, end and night volume percent. Pass start "
        "and/or end as HH:MM (overnight windows wrap midnight, for "
        "example 20:00 to 08:00) and/or volume_pct (0 to 100) and/or "
        "enabled to save."
        + _CONFIRM
    )
    parameters_schema = {"type": "object", "properties": {
        "start": {"type": "string",
                  "description": "Window start as HH:MM."},
        "end": {"type": "string",
                "description": "Window end as HH:MM."},
        "volume_pct": {"type": "integer", "minimum": 0, "maximum": 100,
                       "description": "Night speaker level, 0 to 100."},
        "enabled": {"type": "boolean",
                    "description": "true = quiet hours on."},
    }, "required": []}

    def run(self, **kw: Any) -> Dict[str, Any]:
        from ..audio import night_volume
        mutating = any(kw.get(k) is not None
                       for k in ("start", "end", "volume_pct", "enabled"))
        if mutating:
            try:
                night_volume.set_config(
                    enabled=kw.get("enabled"),
                    start=kw.get("start"),
                    end=kw.get("end"),
                    volume_pct=kw.get("volume_pct"),
                )
            except ValueError as exc:
                raise user_settings.SettingError(str(exc)) from exc
        st = night_volume.status()
        start, end, pct = st["start"], st["end"], st["volume_pct"]
        on = "on" if st["enabled"] else "off"
        say = (f"Sleep (quiet) is {on} from {start} to {end} at {pct} percent.")
        return {"ok": True, "enabled": st["enabled"], "start": start,
                "end": end, "volume_pct": pct, "say": say}


class QuietHoursTool(SleepQuietTool):
    """Alias of sleep_quiet — same store, same behaviour."""
    name = "quiet_hours"
    description = (
        "Alias of sleep_quiet. Read or set the Sleep (quiet) window "
        "(quiet hours / night-volume) stored on the Schedule page and "
        "Settings. Omit every argument to read start, end and night "
        "volume percent. Pass start and/or end as HH:MM and/or "
        "volume_pct and/or enabled to save."
        + _CONFIRM
    )


class ReportSettingsTool(_Tool):
    name = "report_settings"
    description = ("Read back Reachy's current voice-configurable settings: "
                   "volume, idle rest time, idle sleep time, noise wake, wake "
                   "word listening, armed wake words, processing scope, "
                   "thinking cue, voice path, sleep lock and current mode. "
                   "Read-only. "
                   "Summarise it briefly aloud.")

    def run(self, **kw: Any) -> Dict[str, Any]:
        from ..behaviours import listening, sleep_lock
        from ..subconscious import service as sub_service
        from ..guardian import noise_wake
        from .conv_mode_tool import describe_mode
        rest = sub_service.statue_rest_s()
        try:
            from ..guardian.guard_config import DEFAULT_T_IDLE_SLEEP_S as _d
        except Exception:  # noqa: BLE001
            _d = 300.0
        idle = float(user_settings.get("idle_sleep_s", _d))
        noise_return = float(user_settings.get("noise_wake_return_s", 45.0))
        no_person = float(user_settings.get("no_person_aggressive_s", 60.0))
        vol = user_settings.get("volume_pct")
        noise_on = noise_wake.user_enabled()
        sens = user_settings.get("noise_wake_sensitivity", "normal")
        listening_on = listening.enabled()
        locked = sleep_lock.is_locked()
        mode_info = describe_mode()
        armed = user_settings.get("wake_words") or "okay_nabu"
        try:
            from ..core.processing_scope import current as _scope_now
            scope = _scope_now()
        except Exception:
            scope = "cloud"
        try:
            from ..audio import night_volume as _nv
            qh = _nv.status()
        except Exception:
            qh = None
        qh_say = ""
        if qh:
            qh_say = (f"Sleep (quiet) {'on' if qh.get('enabled') else 'off'} "
                      f"{qh.get('start')} to {qh.get('end')} at "
                      f"{qh.get('volume_pct')} percent. ")
        try:
            from ..conversation.voice_mode import current as _voice_now
            voice = _voice_now()
        except Exception:
            voice = "local"
        try:
            from ..expression import think_cue as _tc
            cue = _tc.settings_view()
        except Exception:
            cue = None
        cue_say = ""
        if cue:
            cue_say = (f"Thinking cue: device {cue['device']}, "
                       f"LAN {cue['lan']}, cloud {cue['cloud']} "
                       f"(live {cue['scope']}). ")
        say = (f"Rest after {_fmt_seconds(rest)} idle, sleep after "
               f"{_fmt_seconds(idle)}. After a noise wake I sleep in "
               f"{_fmt_seconds(noise_return)} if nobody talks. If I see "
               f"nobody for {_fmt_seconds(no_person)} I use that short "
               f"timer. Noise wake is "
               f"{'on, ' + sens + ' sensitivity' if noise_on else 'off'}. "
               f"Wake words are {'on' if listening_on else 'off'} "
               f"({armed.replace('_', ' ')}). "
               + ("Sleep is locked. " if locked else "")
               + (f"Preferred volume {vol} percent. " if vol is not None
                  else "Volume uses the default. ")
               + f"Processing is {scope}. "
               + f"Voice path is {voice}. "
               + qh_say
               + cue_say
               + mode_info.get("say", ""))
        return {"ok": True, "statue_rest_s": rest, "idle_sleep_s": idle,
                "processing_scope": scope, "voice_mode": voice,
                "noise_wake_return_s": noise_return,
                "no_person_aggressive_s": no_person,
                "noise_wake_enabled": noise_on, "noise_wake_sensitivity": sens,
                "wake_listening": listening_on, "sleep_locked": locked,
                "volume_pct": vol, "mode": mode_info.get("mode"),
                "quiet_hours": qh, "think_cue": cue, "say": say}


def build_tools() -> List[_Tool]:
    from .conv_mode_tool import build_mode_tools
    return [UnlockSleepTool(), SetIdleRestTimeTool(), SetIdleSleepTimeTool(),
            SetNoiseWakeReturnTimeTool(), SetNoPersonAggressiveTimeTool(),
            SetNoiseWakeTool(),
            SetWakeListeningTool(), SetWakeWordsTool(),
            SetVolumePreferenceTool(), SetProcessingScopeTool(),
            SetThinkCueTool(), SetVoiceModeTool(),
            ReportSettingsTool(), SleepQuietTool(),
            QuietHoursTool(), *build_mode_tools()]


def install_settings_tools(tools: Optional[List[_Tool]] = None):
    """Add the settings tools to conv's registry for this session. Returns a
    restore token for :func:`remove_settings_tools`, or None when conv's tool
    module is not importable (best-effort — never blocks the conv loop)."""
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — settings tools skipped",
                  exc_info=True)
        return None
    try:
        tools = tools if tools is not None else build_tools()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        names = {t.name for t in tools}
        core.ALL_TOOLS = {**core.ALL_TOOLS, **{t.name: t for t in tools}}
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") not in names]
        specs.extend(t.spec() for t in tools)
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv settings tools: %s", sorted(names))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("settings-tool install failed (non-fatal)")
        return None


def remove_settings_tools(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv settings tools")
    except Exception:
        log.debug("settings-tool remove failed (non-fatal)", exc_info=True)

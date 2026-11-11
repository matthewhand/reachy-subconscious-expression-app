"""Give the conversation model an ``audio_control`` tool (volume & SFX toggle).

Allows the voice model to:
* Set speaker playback volume to an exact percentage (0..100).
* Adjust speaker volume by a relative delta (e.g. +10, -10).
* Toggle movement/animation sound effects (SFX) on or off.
* Query current volume and SFX state (when no mutation arguments provided).

Muting or adjusting SFX does not affect speech audio (TTS) or system playback volume.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from ..expression import animation_audio

log = logging.getLogger("conscious.conv_audio")

AUDIO_TOOL_NAME = "audio_control"

_DESCRIPTION = (
    "Control speaker volume and movement/animation sound effects (SFX). "
    "Call this to set volume to an exact percentage (0..100), adjust volume relatively "
    "(e.g. +10 to raise, -10 to lower), or enable/disable movement sound effects (SFX). "
    "If no parameters are given, acts as a query returning the current audio settings."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "volume": {
            "type": "integer",
            "description": "Set speaker volume to exact percentage (0..100).",
            "minimum": 0,
            "maximum": 100,
        },
        "volume_delta": {
            "type": "integer",
            "description": "Relative volume change (e.g. +10 to raise, -10 to lower).",
        },
        "sfx_enabled": {
            "type": "boolean",
            "description": "Enable (true) or disable (false) movement/animation sound effects (SFX).",
        },
    },
    "required": [],
}


class AudioControlTool:
    """A conv-compatible tool that manages volume and SFX toggles.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` for the advertised tool list.
    """

    name = AUDIO_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, volume_controller: Any = None) -> None:
        self._volume = volume_controller

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        volume = kwargs.get("volume")
        volume_delta = kwargs.get("volume_delta")
        sfx_enabled = kwargs.get("sfx_enabled")

        if volume is not None:
            try:
                target = max(0, min(100, int(volume)))
                animation_audio.set_playback_volume(target, volume_ctl=self._volume)
            except Exception:
                log.exception("audio_control: failed to set volume %r", volume)
        elif volume_delta is not None:
            try:
                cur_info = animation_audio.current_playback_volume(volume_ctl=self._volume)
                cur_vol = cur_info.get("volume_pct")
                if cur_vol is None and self._volume is not None and hasattr(self._volume, "current_percent"):
                    try:
                        cur_vol = self._volume.current_percent()
                    except Exception:
                        cur_vol = None
                if cur_vol is None:
                    cur_vol = 50
                target = max(0, min(100, int(cur_vol) + int(volume_delta)))
                animation_audio.set_playback_volume(target, volume_ctl=self._volume)
            except Exception:
                log.exception("audio_control: failed to apply volume delta %r", volume_delta)

        if sfx_enabled is not None:
            try:
                animation_audio.set_sound_enabled(
                    bool(sfx_enabled),
                    volume_ctl=self._volume,
                    mute_volume=False,
                )
            except Exception:
                log.exception("audio_control: failed to set sfx_enabled %r", sfx_enabled)

        cur_info = animation_audio.current_playback_volume(volume_ctl=self._volume)
        cur_vol = cur_info.get("volume_pct")
        if cur_vol is None and self._volume is not None and hasattr(self._volume, "current_percent"):
            try:
                cur_vol = self._volume.current_percent()
            except Exception:
                cur_vol = None
        cur_sfx = bool(animation_audio.sound_enabled())

        return {
            "ok": True,
            "volume_pct": cur_vol,
            "sfx_enabled": cur_sfx,
        }


def install_audio_tool(
    volume_controller: Any = None,
    tool: Optional[AudioControlTool] = None,
):
    """Add the ``audio_control`` tool to conv's registry for this session.

    Injects into conv's two registry globals, capturing the optional
    ``volume_controller``. Returns an opaque restore token (the saved registry
    globals) for :func:`remove_audio_tool`, or ``None`` if conv's tool module
    could not be imported (best-effort — must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — audio-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or AudioControlTool(volume_controller=volume_controller)
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, AUDIO_TOOL_NAME: tool}
        # Replace any stale spec of the same name, then append a fresh one.
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != AUDIO_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv audio_control tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("audio-tool install failed (non-fatal)")
        return None


def remove_audio_tool(token: Any) -> None:
    """Restore conv's registry from an :func:`install_audio_tool` token.

    Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv audio_control tool")
    except Exception:
        log.debug("audio-tool remove failed (non-fatal)", exc_info=True)

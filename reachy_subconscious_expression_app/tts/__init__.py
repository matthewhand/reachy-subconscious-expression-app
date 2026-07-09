"""TTS engine layer.

Three engines: espeak (error-fallback only), piper (neural), supertonic (neural).
Selectable via env var REACHY_TTS_ENGINE or the WebUI Voice tab.

**WIP / DEFAULT OFF:** announcement TTS does not match the conversation
agent's voice. The master gate (:mod:`.gate`) defaults off so the robot
stays silent on this path until operators deliberately enable it.

The motor-safety contract: TTS engines synthesize to a wav file, then `aplay`
plays it through `plug:reachymini_audio_sink`. No ReachyMini context needed,
so this path does not require the motor lock.
"""

from .gate import enabled, set_enabled
from .engines import (
    DEFAULT_ENGINE,
    ENGINES,
    TTSEngine,
    get_engine,
    list_voices,
    speak,
)
from .packages import (
    install as install_engine_package,
    status_all as package_status_all,
    uninstall as uninstall_engine_package,
)

__all__ = [
    "DEFAULT_ENGINE",
    "ENGINES",
    "TTSEngine",
    "enabled",
    "set_enabled",
    "get_engine",
    "list_voices",
    "speak",
    "install_engine_package",
    "uninstall_engine_package",
    "package_status_all",
]

"""App-side switch: SDK websocket client without permessage-deflate (#211).

``reachy_mini.io.ws_client.WSClient`` calls ``ws_sync.connect(uri)`` with
no options, so websockets offers permessage-deflate and every daemon state
frame is inflated in Python on the client's recv thread (py-spy r208/r209:
~110-160 samples per chat). The SDK does not expose a compression option.
With ``REACHY_SDK_WS_NO_COMPRESSION=1`` this module shadows the
``ws_sync`` name *inside that one SDK module* with a shim whose
``connect`` passes ``compression=None``. The installed package files are
not edited, and other users of websockets.sync.client are unaffected. The
daemon simply answers without the extension; its config is unchanged.
Default off. A bad flag or an unexpected SDK shape raises.
"""

from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger("core.sdk_ws_options")

ENV = "REACHY_SDK_WS_NO_COMPRESSION"


def enabled() -> bool:
    raw = os.environ.get(ENV, "").strip()
    if raw in ("", "0"):
        return False
    if raw == "1":
        return True
    raise ValueError(f"{ENV}={raw!r}: expected '0' or '1'")


class _NoCompressionWsSync:
    """Delegates to the real websockets.sync.client, forcing compression=None."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def connect(self, uri: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs["compression"] = None
        return self._real.connect(uri, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def install(ws_client_module: Any = None) -> None:
    if ws_client_module is None:
        from reachy_mini.io import ws_client as ws_client_module
    current = ws_client_module.ws_sync  # AttributeError if the SDK changed
    if isinstance(current, _NoCompressionWsSync):
        return
    ws_client_module.ws_sync = _NoCompressionWsSync(current)
    log.info("SDK ws client: permessage-deflate disabled (%s=1)", ENV)


def install_from_env(ws_client_module: Any = None) -> bool:
    if not enabled():
        return False
    install(ws_client_module)
    return True

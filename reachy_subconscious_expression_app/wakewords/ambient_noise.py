"""Moved to ``reachy_subconscious_expression_app.audio.ambient_noise`` (restructure
2026-06-16) — it's a mic-RMS publisher, an audio concern, not a wakeword one.
Compat alias shim kept for one deployed cycle so any not-yet-restarted process /
external caller importing the old path keeps working (including private names +
monkeypatch targets); drop this file once a deploy has cycled. In-repo source
imports the new path directly. See reachy-boot/RESTRUCTURE_LOG.md."""

import sys as _sys

from ..audio import ambient_noise as _moved

_sys.modules[__name__] = _moved

"""Moved to ``reachy_subconscious_expression_app.expression.primitive_tags`` (restructure
2026-06-16). Compat alias shim kept for one deployed cycle so any not-yet
-restarted process / external caller importing the old path keeps working
(including private names + monkeypatch targets); drop this file once a deploy has
cycled. In-repo source imports the new path directly. See
reachy-boot/RESTRUCTURE_LOG.md."""

import sys as _sys

from .expression import primitive_tags as _moved

_sys.modules[__name__] = _moved

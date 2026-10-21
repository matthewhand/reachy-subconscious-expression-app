"""Issue #116 — _grab_live_frame holds media; re-acquires only after an error."""

from __future__ import annotations

import sys
import types

from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious import service as svc


class _Media:
    def __init__(self, frames=None, error=None):
        self.frames = list(frames or [object()])
        self.error = error
        self.n = 0

    def get_frame(self):
        self.n += 1
        if self.error is not None:
            raise self.error
        if not self.frames:
            return None
        return self.frames.pop(0)


def _guardian(media):
    g = Guardian.__new__(Guardian)
    g._reachy = type("R", (), {"media": media})()
    return g


def setup_function(_fn):
    svc.reset_media_hold()
    svc._http_opener_obj = None


def test_grab_live_frame_calls_hold_not_acquire(monkeypatch):
    acquire: list[float] = []
    holds: list[float] = []
    monkeypatch.setattr(svc, "_acquire_media", lambda t: acquire.append(t) or True)
    monkeypatch.setattr(svc, "hold_media", lambda t: holds.append(t) or True)
    fake = types.ModuleType("reachy_subconscious_expression_app.guard.look_at")
    fake.encode_jpeg = lambda _f: b"\xff\xd8x"
    monkeypatch.setitem(
        sys.modules, "reachy_subconscious_expression_app.guard.look_at", fake)
    g = _guardian(_Media(frames=[object(), object()]))
    g._grab_live_frame()
    g._grab_live_frame()
    assert holds == [3.0, 3.0]
    assert acquire == []


def test_grab_live_frame_resets_hold_on_get_frame_error(monkeypatch):
    monkeypatch.setattr(svc, "_acquire_media", lambda _t: True)
    assert svc.hold_media(3.0) is True
    assert svc.media_is_held() is True
    g = _guardian(_Media(error=RuntimeError("camera dead")))
    frame, jpeg = g._grab_live_frame()
    assert frame is None and jpeg is None
    assert svc.media_is_held() is False

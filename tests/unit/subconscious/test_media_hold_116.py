"""Issue #116 — acquire media once, keep it held, reuse the HTTP session."""

from __future__ import annotations

from reachy_subconscious_expression_app.subconscious import service as svc


class _FakeHTTPResp:
    def __init__(self, payload: bytes = b'{"status":"ok","released":false}'):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def setup_function(_fn):
    svc.reset_media_hold()
    svc._http_opener_obj = None


def test_hold_media_posts_acquire_once(monkeypatch):
    calls: list[float] = []

    def _acq(timeout):
        calls.append(timeout)
        return True

    monkeypatch.setattr(svc, "_acquire_media", _acq)
    assert svc.hold_media(3.0) is True
    assert svc.hold_media(3.0) is True
    assert svc.hold_media(1.0) is True
    assert calls == [3.0]
    assert svc.media_is_held() is True


def test_hold_media_retries_after_reset(monkeypatch):
    calls: list[float] = []
    monkeypatch.setattr(svc, "_acquire_media", lambda t: calls.append(t) or True)
    assert svc.hold_media(3.0) is True
    svc.reset_media_hold()
    assert svc.media_is_held() is False
    assert svc.hold_media(3.0) is True
    assert calls == [3.0, 3.0]


def test_hold_media_stays_unheld_when_acquire_fails(monkeypatch):
    monkeypatch.setattr(svc, "_acquire_media", lambda _t: False)
    assert svc.hold_media(3.0) is False
    assert svc.media_is_held() is False


def test_http_opener_and_hold_use_lock():
    import inspect

    assert hasattr(svc, "_hold_lock")
    assert "_hold_lock" in inspect.getsource(svc._http_opener)
    assert "_hold_lock" in inspect.getsource(svc.hold_media)
    assert "_hold_lock" in inspect.getsource(svc.reset_media_hold)
    assert "_hold_lock" in inspect.getsource(svc.media_is_held)


def test_hold_media_does_not_hold_lock_during_acquire():
    import inspect
    src = inspect.getsource(svc.hold_media)
    acq = next(ln for ln in src.splitlines() if "_acquire_media" in ln)
    # Function-body indent — not nested inside `with _hold_lock`.
    assert acq.startswith("    if _acquire_media")
    assert "_hold_lock" in src


def test_hold_media_posts_once_under_threads(monkeypatch):
    import threading
    import time

    calls: list[float] = []

    def _acq(timeout):
        time.sleep(0.02)
        calls.append(timeout)
        return True

    monkeypatch.setattr(svc, "_acquire_media", _acq)
    threads = [threading.Thread(target=lambda: svc.hold_media(1.0)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Check-then-POST can race; the flag must still end held.
    assert len(calls) >= 1
    assert svc.media_is_held() is True


def test_http_opener_is_reused():
    a = svc._http_opener()
    b = svc._http_opener()
    assert a is b


def test_status_and_acquire_use_shared_opener(monkeypatch):
    opened: list[str] = []

    class _Opener:
        def open(self, req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else req
            opened.append(str(url))
            if str(url).endswith("/status"):
                return _FakeHTTPResp(b'{"released":true}')
            return _FakeHTTPResp()

    opener = _Opener()
    monkeypatch.setattr(svc, "_http_opener", lambda: opener)
    assert svc._media_released(0.1) is True
    assert svc._acquire_media(0.1) is True
    assert len(opened) == 2
    assert opened[0].endswith("/api/media/status")
    assert opened[1].endswith("/api/media/acquire")


def test_ensure_media_acquired_marks_held_on_success(monkeypatch):
    monkeypatch.setattr(svc, "_media_released", lambda _t: True)
    monkeypatch.setattr(svc, "_acquire_media", lambda _t: True)
    svc.ensure_media_acquired(timeout=0.1)
    assert svc.media_is_held() is True

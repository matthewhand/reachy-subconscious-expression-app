"""Tests for M96 — FTP detection-frame integration + detection feed + typed routing.

Fully offline. The single network seam (``FTPIntegration._connect``) is patched
to a fake FTP that records ``storbinary`` calls — nothing touches a real server.
The ``_isolate_ftp_integration`` conftest fixture keeps config + secret per-test.
"""

from __future__ import annotations

from io import BytesIO

import pytest

from reachy_subconscious_expression_app.integrations import ftp as ftpmod
from reachy_subconscious_expression_app.integrations.detection_feed import DetectionFeed
from reachy_subconscious_expression_app.integrations.dispatcher import IntegrationDispatcher


# --------------------------------------------------------------------------
# typed routing (base + dispatcher)
# --------------------------------------------------------------------------


class _Recorder:
    """Minimal integration double recording the events it's handed."""

    def __init__(self, key, event_types):
        self.key = key
        self.event_types = tuple(event_types)
        self.seen = []

    def handles(self, t):
        return (t or "categorisation") in self.event_types

    def on_event(self, e):
        self.seen.append(e)


def test_default_event_type_is_categorisation():
    r = _Recorder("x", ("categorisation",))
    assert r.handles("categorisation") and r.handles(None)
    assert not r.handles("detection")


def test_dispatcher_routes_only_categorisation_handlers():
    cat = _Recorder("cat", ("categorisation",))
    det = _Recorder("det", ("detection",))
    d = IntegrationDispatcher(read_events=lambda: [], enabled_provider=lambda: [cat, det])
    fanned = d._fan_out({"text": "hi", "ts": 1.0}, [cat, det])
    assert fanned == 1                       # only the categorisation handler
    assert cat.seen and not det.seen
    assert cat.seen[0]["type"] == "categorisation"   # event tagged


# --------------------------------------------------------------------------
# FTP integration — config / secret / status
# --------------------------------------------------------------------------


def _configure(monkeypatch, *, enabled=True, tls=False, password="pw-secret"):
    ftpmod.set_config(host="ftp.example.com", port=21, user="bot",
                      remote_dir="frames", tls=tls, enabled=enabled)
    monkeypatch.setenv("FTP_PASSWORD", password)


def test_not_configured_without_password(monkeypatch):
    ftpmod.set_config(host="h", user="u", enabled=True)
    assert ftpmod.INSTANCE.is_configured() is False


def test_configured_with_host_user_password(monkeypatch):
    _configure(monkeypatch)
    assert ftpmod.INSTANCE.is_configured() is True
    assert ftpmod.INSTANCE.is_enabled() is True


def test_config_file_over_env_precedence(monkeypatch):
    monkeypatch.setenv("FTP_HOST", "env-host")
    assert ftpmod.config()["host"] == "env-host"      # env when no file value
    ftpmod.set_config(host="file-host")
    assert ftpmod.config()["host"] == "file-host"     # file wins


def test_secret_status_is_masked(monkeypatch):
    monkeypatch.setenv("FTP_PASSWORD", "supersecretpw")
    st = ftpmod.INSTANCE.secret_status()[ftpmod.KEY_PASSWORD]
    assert st["set"] is True and st["length"] == len("supersecretpw")
    assert st["last4"] == "etpw"
    # the raw value never appears in the masked descriptor
    assert "supersecretpw" not in str(st)


def test_status_severity_idle_when_disabled(monkeypatch):
    _configure(monkeypatch, enabled=False)
    assert ftpmod.INSTANCE.status()["severity"] == "idle"


def test_status_severity_ready_when_enabled(monkeypatch):
    _configure(monkeypatch, enabled=True)
    assert ftpmod.INSTANCE.status()["severity"] == "ready"


def test_remote_filename_uses_id_and_label():
    name = ftpmod.remote_filename({"id": "f-99", "labels": ["person"]})
    assert name == "reachy-f-99-person.jpg"
    assert ftpmod.remote_filename({"id": "x/../y"}).startswith("reachy-")  # sanitised
    assert "/" not in ftpmod.remote_filename({"id": "a/b", "labels": ["c d"]})


# --------------------------------------------------------------------------
# FTP upload — mocked _connect
# --------------------------------------------------------------------------


class _FakeFTP:
    def __init__(self):
        self.stored = []
        self.cwds = []
        self.quit_called = False

    def cwd(self, d):
        self.cwds.append(d)

    def storbinary(self, cmd, fp):
        self.stored.append((cmd, fp.read()))

    def quit(self):
        self.quit_called = True


def test_upload_bytes_stores_and_quits(monkeypatch):
    _configure(monkeypatch)
    fake = _FakeFTP()
    monkeypatch.setattr(ftpmod.INSTANCE, "_connect", lambda: fake)
    res = ftpmod.INSTANCE.upload_bytes(b"JPEGDATA", "reachy-1.jpg")
    assert res["ok"] is True and res["bytes"] == 8
    assert fake.cwds == ["frames"]
    assert fake.stored == [("STOR reachy-1.jpg", b"JPEGDATA")]
    assert fake.quit_called is True


def test_upload_failure_is_swallowed(monkeypatch):
    _configure(monkeypatch)

    def boom():
        raise OSError("connection refused")

    monkeypatch.setattr(ftpmod.INSTANCE, "_connect", boom)
    res = ftpmod.INSTANCE.upload_bytes(b"x", "f.jpg")
    assert res["ok"] is False and "exception" in res["error"]


def test_on_event_uploads_detection_frame(monkeypatch):
    _configure(monkeypatch)
    fake = _FakeFTP()
    monkeypatch.setattr(ftpmod.INSTANCE, "_connect", lambda: fake)
    ftpmod.INSTANCE.on_event({
        "type": "detection", "id": "f-7", "labels": ["person"],
        "jpeg": b"FRAMEBYTES",
    })
    assert len(fake.stored) == 1
    cmd, data = fake.stored[0]
    assert cmd == "STOR reachy-f-7-person.jpg" and data == b"FRAMEBYTES"


def test_on_event_noop_when_disabled(monkeypatch):
    _configure(monkeypatch, enabled=False)
    fake = _FakeFTP()
    monkeypatch.setattr(ftpmod.INSTANCE, "_connect", lambda: fake)
    ftpmod.INSTANCE.on_event({"type": "detection", "id": "f", "jpeg": b"x"})
    assert fake.stored == []


def test_on_event_ignores_non_detection(monkeypatch):
    _configure(monkeypatch)
    fake = _FakeFTP()
    monkeypatch.setattr(ftpmod.INSTANCE, "_connect", lambda: fake)
    ftpmod.INSTANCE.on_event({"type": "categorisation", "text": "hi"})
    assert fake.stored == []


# --------------------------------------------------------------------------
# detection feed — tail / dedup / cap / routing
# --------------------------------------------------------------------------


def _frame(i, det=True):
    return {"id": f"f{i}", "ts": float(i),
            "detections": [{"label": "person"}] if det else []}


def test_feed_primes_without_delivering():
    det = _Recorder("ftp", ("detection",))
    feed = DetectionFeed(read_frames=lambda n: [_frame(2), _frame(1)],
                         enabled_provider=lambda: [det])
    v = feed.tick()
    assert v["verdict"] == "primed"
    assert det.seen == []                      # tail-from-EOF: no backlog replay


def test_feed_delivers_new_frames_oldest_first():
    det = _Recorder("ftp", ("detection",))
    frames = [_frame(1)]
    feed = DetectionFeed(read_frames=lambda n: list(frames),
                         enabled_provider=lambda: [det])
    feed.tick()                                # prime on f1
    frames.insert(0, _frame(3)); frames.insert(0, _frame(2))  # newest-first list
    # wait — keep newest-first ordering: [f3? ] ; rebuild correctly below
    frames[:] = [_frame(3), _frame(2), _frame(1)]
    v = feed.tick()
    assert v["verdict"] == "delivered"
    ids = [e["id"] for e in det.seen]
    assert ids == ["f2", "f3"]                 # oldest→newest, f1 already seen


def test_feed_dedups_by_id():
    det = _Recorder("ftp", ("detection",))
    frames = [_frame(1)]
    feed = DetectionFeed(read_frames=lambda n: list(frames),
                         enabled_provider=lambda: [det])
    feed.tick()
    frames[:] = [_frame(2), _frame(1)]
    feed.tick()                                # delivers f2
    feed.tick()                                # same frames -> noop
    assert [e["id"] for e in det.seen] == ["f2"]


def test_feed_caps_burst_to_max_per_tick():
    det = _Recorder("ftp", ("detection",))
    frames = [_frame(0)]
    feed = DetectionFeed(read_frames=lambda n: list(frames),
                         enabled_provider=lambda: [det], max_per_tick=2)
    feed.tick()
    frames[:] = [_frame(5), _frame(4), _frame(3), _frame(2), _frame(1)]
    feed.tick()
    # only the most-recent 2 delivered (cap), oldest→newest within the batch
    assert [e["id"] for e in det.seen] == ["f4", "f5"]


def test_feed_idle_when_no_detection_integration():
    cat = _Recorder("slack", ("categorisation",))
    frames = [_frame(1)]
    feed = DetectionFeed(read_frames=lambda n: list(frames),
                         enabled_provider=lambda: [cat])
    feed.tick()
    frames[:] = [_frame(2), _frame(1)]
    v = feed.tick()
    assert v["verdict"] == "idle"
    assert cat.seen == []                       # categorisation handler skipped


def test_feed_event_shape_has_type_and_labels():
    det = _Recorder("ftp", ("detection",))
    frames = [_frame(1)]
    feed = DetectionFeed(read_frames=lambda n: list(frames),
                         enabled_provider=lambda: [det])
    feed.tick()
    frames[:] = [_frame(2), _frame(1)]
    feed.tick()
    e = det.seen[0]
    assert e["type"] == "detection" and e["id"] == "f2" and e["labels"] == ["person"]


# --------------------------------------------------------------------------
# WebUI routes + page (generalised from slack to key-dispatched)
# --------------------------------------------------------------------------

from fastapi.testclient import TestClient  # noqa: E402
from reachy_subconscious_expression_app.webui import server  # noqa: E402


@pytest.fixture
def client():
    return TestClient(server.app)


def test_ftp_panel_renders_on_integrations_page(client):
    t = client.get("/integrations").text
    assert 'data-testid="ftp-panel"' in t
    assert 'data-testid="ftp-host"' in t
    assert 'data-testid="ftp-enabled-toggle"' in t
    assert "FTP_PASSWORD" in t


def test_ftp_config_route_roundtrip(client):
    r = client.post("/integrations/config", data={
        "key": "ftp", "host": "ftp.example.net", "port": "2121",
        "user": "bot", "remote_dir": "frames", "tls": "1", "enabled": "1"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    cfg = body["config"]
    assert cfg["host"] == "ftp.example.net" and cfg["port"] == 2121
    assert cfg["tls"] is True and cfg["enabled"] is True


def test_ftp_config_route_bad_port_is_400(client):
    r = client.post("/integrations/config",
                    data={"key": "ftp", "port": "notanint"})
    assert r.status_code == 400


def test_ftp_secret_route_sets_masked(client, monkeypatch, tmp_path):
    # route through the credentials path into an isolated .env
    monkeypatch.setenv("REACHY_ENV_FILE", str(tmp_path / ".env"))
    from reachy_subconscious_expression_app.core import credentials
    monkeypatch.setattr(credentials, "DEFAULT_ENV_FILE", tmp_path / ".env")
    r = client.post("/integrations/secret",
                    data={"key": "FTP_PASSWORD", "action": "set",
                          "value": "hunter2pw"})
    assert r.status_code == 200 and r.json()["ok"] is True
    masked = r.json()["masked"]
    assert masked["set"] is True and "hunter2pw" not in str(masked)


def test_ftp_test_route_not_configured_is_400(client):
    r = client.post("/integrations/test", data={"key": "ftp"})
    assert r.status_code == 400
    assert r.json()["error"] == "not_configured"

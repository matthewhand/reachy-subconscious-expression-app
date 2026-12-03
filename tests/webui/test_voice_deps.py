"""Voice-tab optional TTS package install/uninstall routes."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.tts.packages as pkgs
import reachy_subconscious_expression_app.webui.server as server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def fake_status(monkeypatch):
    def _st(engine_id, installed=False, pkg=0, models=0):
        return pkgs.EnginePackageStatus(
            engine_id=engine_id,
            label=engine_id,
            description="test",
            size_hint="tiny",
            extra=f"tts-{engine_id}",
            pip_packages=[engine_id],
            import_name=engine_id,
            installed=installed,
            package_bytes=pkg,
            model_cache_bytes=models,
            total_bytes=pkg + models,
            package_human=pkgs._human(pkg),
            model_cache_human=pkgs._human(models),
            total_human=pkgs._human(pkg + models),
            model_cache_paths=[],
        )

    monkeypatch.setattr(
        pkgs, "status_all",
        lambda: [_st("piper", installed=True, pkg=1_000_000, models=2_000_000),
                 _st("supertonic", installed=False)],
    )
    return _st


def test_voice_page_includes_optional_deps_panel(client, fake_status):
    r = client.get("/voice")
    assert r.status_code == 200
    assert 'data-testid="voice-optional-deps"' in r.text
    assert 'data-testid="voice-dep-install"' in r.text
    assert 'data-testid="voice-dep-uninstall"' in r.text
    assert "Optional on-device engines" in r.text


def test_voice_deps_status_endpoint(client, fake_status):
    r = client.get("/voice/deps")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    ids = {e["engine_id"] for e in body["engines"]}
    assert ids == {"piper", "supertonic"}
    piper = next(e for e in body["engines"] if e["engine_id"] == "piper")
    assert piper["installed"] is True
    assert piper["total_bytes"] == 3_000_000


def test_voice_deps_install_success(client, monkeypatch, fake_status):
    called = {}

    def _install(eid):
        called["eid"] = eid
        return {
            "ok": True,
            "action": "install",
            "engine_id": eid,
            "elapsed_s": 0.1,
            "status": fake_status(eid, installed=True, pkg=100).as_dict(),
            "pip_stdout_tail": "ok",
        }

    monkeypatch.setattr(pkgs, "install", _install)
    r = client.post("/voice/deps/install", json={"engine": "piper"})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    # poll until done
    for _ in range(50):
        jr = client.get(f"/voice/deps/jobs/{job_id}")
        if jr.json()["state"] in ("done", "error"):
            break
        time.sleep(0.02)
    body = jr.json()
    assert body["state"] == "done"
    assert body["result"]["ok"] is True
    assert called["eid"] == "piper"


def test_voice_deps_install_unknown_400(client, monkeypatch):
    # Unknown engine now fails inside the job; the POST still 202s and the
    # job records the error.
    def _raise(eid):
        raise pkgs.PackageError(f"unknown optional engine {eid!r}")

    monkeypatch.setattr(pkgs, "install", _raise)
    r = client.post("/voice/deps/install", json={"engine": "espeak"})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    for _ in range(50):
        jr = client.get(f"/voice/deps/jobs/{job_id}")
        if jr.json()["state"] in ("done", "error"):
            break
        time.sleep(0.02)
    assert jr.json()["state"] == "error"
    assert "unknown optional engine" in jr.json()["error"]


def test_voice_deps_uninstall_success(client, monkeypatch, fake_status):
    called = {}

    def _uninstall(eid, clear_models=True):
        called["eid"] = eid
        called["clear"] = clear_models
        return {
            "ok": True,
            "action": "uninstall",
            "engine_id": eid,
            "elapsed_s": 0.1,
            "models_freed_bytes": 42,
            "models_freed_human": "42 B",
            "status": fake_status(eid, installed=False).as_dict(),
            "pip_stdout_tail": "ok",
            "warning": "note",
        }

    monkeypatch.setattr(pkgs, "uninstall", _uninstall)
    r = client.post("/voice/deps/uninstall",
                    json={"engine": "supertonic", "clear_models": False})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    for _ in range(50):
        jr = client.get(f"/voice/deps/jobs/{job_id}")
        if jr.json()["state"] in ("done", "error"):
            break
        time.sleep(0.02)
    body = jr.json()
    assert body["state"] == "done"
    assert body["result"]["ok"] is True
    assert called == {"eid": "supertonic", "clear": False}


def test_voice_deps_unknown_job_404(client):
    r = client.get("/voice/deps/jobs/nope")
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_voice_deps_install_requires_admin_when_enforced(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token-test")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "adm-token-test")
    monkeypatch.setattr(
        pkgs, "install",
        lambda eid: {"ok": True, "action": "install", "engine_id": eid,
                     "elapsed_s": 0, "status": {}, "pip_stdout_tail": ""},
    )
    lan = TestClient(server.app, client=("192.0.2.5", 12345))
    r = lan.post("/voice/deps/install", json={"engine": "piper"},
                 headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 401
    r = lan.post("/voice/deps/install", json={"engine": "piper"},
                 headers={"Authorization": "Bearer adm-token-test"})
    assert r.status_code == 202
    assert r.json()["ok"] is True

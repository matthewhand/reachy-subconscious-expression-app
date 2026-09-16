"""WebUI dual-bind TLS (HTTP 8082 + HTTPS 8083)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.webui import tls


def test_tls_port_default_and_disable(monkeypatch):
    monkeypatch.delenv("WEBUI_TLS_PORT", raising=False)
    assert tls.tls_port() == 8083
    assert tls.tls_port("0") == 0
    assert tls.tls_port("off") == 0
    assert tls.tls_port("8443") == 8443
    monkeypatch.setenv("WEBUI_TLS_PORT", "9443")
    assert tls.tls_port() == 9443


def test_cert_dir_honors_xdg_and_override(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("WEBUI_TLS_DIR", raising=False)
    d = tls.cert_dir()
    assert d == tmp_path / "xdg" / "reachy" / "webui-tls"
    assert d.is_dir()
    other = tmp_path / "custom"
    monkeypatch.setenv("WEBUI_TLS_DIR", str(other))
    assert tls.cert_dir() == other
    assert other.is_dir()


def test_ensure_self_signed_writes_pem(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    ok = tls.ensure_self_signed(cert, key, names=["localhost", "127.0.0.1", "10.0.0.39"])
    if not ok:
        pytest.skip("openssl not available")
    assert cert.is_file() and key.is_file()
    body = cert.read_text()
    assert "BEGIN CERTIFICATE" in body
    # second call is a no-op (does not rewrite)
    mtime = cert.stat().st_mtime
    assert tls.ensure_self_signed(cert, key, names=["localhost"]) is True
    assert cert.stat().st_mtime == mtime


def test_resolve_bind_none_when_disabled(monkeypatch):
    monkeypatch.setenv("WEBUI_TLS_PORT", "0")
    assert tls.resolve_bind() is None


def test_resolve_bind_returns_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBUI_TLS_PORT", "8443")
    monkeypatch.setenv("WEBUI_TLS_DIR", str(tmp_path))
    bind = tls.resolve_bind()
    if bind is None:
        pytest.skip("openssl not available")
    assert bind.port == 8443
    assert bind.certfile == tmp_path / "cert.pem"
    assert bind.keyfile == tmp_path / "key.pem"


def test_san_ext_mixes_dns_and_ip():
    ext = tls._san_ext(["localhost", "10.0.0.39", "reachy-mini.local"])
    assert "DNS:localhost" in ext
    assert "IP:10.0.0.39" in ext
    assert "DNS:reachy-mini.local" in ext


def test_webui_cert_download():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    r = TestClient(server.app).get("/webui-cert.pem")
    if r.status_code == 404:
        pytest.skip("no TLS cert generated in this environment")
    assert r.status_code == 200
    assert b"BEGIN CERTIFICATE" in r.content


def test_lan_names_includes_localhost():
    names = tls.lan_names()
    assert "localhost" in names
    assert "127.0.0.1" in names

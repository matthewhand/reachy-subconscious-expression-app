"""WebUI TLS: second-port HTTPS next to HTTP 8082.

Browsers only allow ``getUserMedia`` (laptop/phone mic) in a secure
context. ``http://<lan-ip>:8082`` is not one; ``https://<lan-ip>:8083``
is, once the operator trusts the cert.

HTTP stays on :8082 for on-box curl, HA, and existing LAN tools. HTTPS
is a second uvicorn bind (not :8443 — the Mini daemon already owns that).
Disable with ``WEBUI_TLS_PORT=0``.
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("webui.tls")

TLS_PORT_ENV = "WEBUI_TLS_PORT"
TLS_CERT_ENV = "WEBUI_TLS_CERT"
TLS_KEY_ENV = "WEBUI_TLS_KEY"
TLS_DIR_ENV = "WEBUI_TLS_DIR"
# 8443 is already the Reachy Mini daemon (wireless). Sit next to HTTP 8082.
DEFAULT_TLS_PORT = 8083


@dataclass(frozen=True)
class TlsBind:
    port: int
    certfile: Path
    keyfile: Path


def tls_port(raw: str | None = None) -> int:
    """HTTPS port. ``0`` / empty / ``off`` disables. Default 8083."""
    text = (raw if raw is not None else os.environ.get(TLS_PORT_ENV, "")).strip().lower()
    if text in ("", "default"):
        return DEFAULT_TLS_PORT
    if text in ("0", "off", "false", "no", "disable", "disabled"):
        return 0
    try:
        port = int(text)
    except ValueError:
        log.warning("invalid %s=%r; TLS disabled", TLS_PORT_ENV, text)
        return 0
    if port < 0 or port > 65535:
        log.warning("invalid %s=%r; TLS disabled", TLS_PORT_ENV, text)
        return 0
    return port


def cert_dir() -> Path:
    override = (os.environ.get(TLS_DIR_ENV) or "").strip()
    if override:
        p = Path(override)
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        p = Path(base) / "reachy" / "webui-tls"
    p.mkdir(parents=True, exist_ok=True)
    return p


def cert_paths() -> tuple[Path, Path]:
    cert = Path(os.environ.get(TLS_CERT_ENV) or cert_dir() / "cert.pem")
    key = Path(os.environ.get(TLS_KEY_ENV) or cert_dir() / "key.pem")
    return cert, key


def lan_names() -> list[str]:
    """Hostnames + IPs to stamp into the self-signed SAN list."""
    names: list[str] = ["localhost"]
    try:
        hn = socket.gethostname().strip()
        if hn:
            names.append(hn)
            if "." not in hn:
                names.append(f"{hn}.local")
    except Exception:
        pass
    ips: set[str] = {"127.0.0.1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("1.1.1.1", 80))
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2)
        for tok in out.split():
            if tok.count(".") == 3:
                ips.add(tok)
    except Exception:
        pass
    names.extend(sorted(ips))
    # de-dupe, keep order
    seen: set[str] = set()
    ordered: list[str] = []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            ordered.append(n)
    return ordered


def _san_ext(names: list[str]) -> str:
    parts: list[str] = []
    for n in names:
        if n.count(".") == 3 and all(p.isdigit() for p in n.split(".")):
            parts.append(f"IP:{n}")
        elif ":" in n:
            parts.append(f"IP:{n}")
        else:
            parts.append(f"DNS:{n}")
    return "subjectAltName=" + ",".join(parts)


def ensure_self_signed(cert: Path, key: Path, names: list[str] | None = None) -> bool:
    """Create cert+key with openssl if either file is missing. Returns True if usable."""
    if cert.is_file() and key.is_file():
        return True
    names = names or lan_names()
    cert.parent.mkdir(parents=True, exist_ok=True)
    key.parent.mkdir(parents=True, exist_ok=True)
    san = _san_ext(names)
    cn = names[0] if names else "reachy"
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
        "-days", "825", "-nodes",
        "-keyout", str(key),
        "-out", str(cert),
        "-subj", f"/CN={cn}",
        "-addext", san,
    ]
    try:
        subprocess.run(
            cmd, check=True, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
    except FileNotFoundError:
        log.error("openssl not found; cannot auto-generate WebUI TLS cert")
        return False
    except subprocess.CalledProcessError as e:
        log.error("openssl cert generate failed: %s", (e.stderr or "")[:400])
        return False
    except Exception:
        log.exception("openssl cert generate failed")
        return False
    try:
        os.chmod(key, 0o600)
        os.chmod(cert, 0o644)
    except Exception:
        pass
    log.info("generated self-signed WebUI TLS cert %s SAN=%s", cert, san)
    return cert.is_file() and key.is_file()


def resolve_bind() -> TlsBind | None:
    """Return HTTPS bind info, or None when TLS is off / certs unavailable."""
    port = tls_port()
    if port == 0:
        return None
    cert, key = cert_paths()
    if not ensure_self_signed(cert, key):
        return None
    return TlsBind(port=port, certfile=cert, keyfile=key)

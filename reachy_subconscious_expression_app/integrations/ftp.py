"""M96 — FTP integration: guard CV-detection frame → upload to an FTP/FTPS server.

The second integration on the M95 framework, and the first DETECTION-typed one:
where Slack consumes ``categorisation`` events, this consumes ``detection``
events emitted by the :mod:`detection_feed` when the guard patrol saves a
frame whose M86 detector metadata identifies object(s)/person. Each such frame
is uploaded to a configured FTP server.

Config & secret model (mirrors slack.py)
---------------------------------------
* **Secret** (masked, via the M16 credentials family — never echoed):
    - ``FTP_PASSWORD`` — the login password. REQUIRED to upload.
* **Plain file-backed config** (file > env > defaults, atomic writes,
  ``REACHY_FTP_*`` env overrides):
    - ``host``        (``FTP_HOST``)       — server hostname. REQUIRED.
    - ``port``        (``FTP_PORT``)       — default 21.
    - ``user``        (``FTP_USER``)       — login user. REQUIRED.
    - ``remote_dir``  (``FTP_REMOTE_DIR``) — target directory, default ".".
    - ``tls``         (``FTP_TLS``)        — FTPS (explicit TLS), default off.
    - ``enabled``     (``FTP_ENABLED``)    — toggle, default OFF.

``is_configured()`` ⇔ host AND user AND password present. The dispatcher only
calls ``on_event`` when configured AND enabled, but ``on_event`` re-checks.

Network
-------
stdlib ``ftplib`` (``FTP`` / ``FTP_TLS``), no new dependency. The single network
seam is :meth:`_connect` — tests patch it to a fake transport so nothing touches
a real server. Every failure is swallowed + logged; ``on_event`` never raises
into the feed.
"""

from __future__ import annotations

import ftplib
import json
import logging
import os
from typing import Any

from ..core.credentials import read_env_file
from ..core.state_paths import persistent_path as _persistent_path
from .base import Integration

log = logging.getLogger("integrations.ftp")

CONFIG_FILE = _persistent_path("REACHY_FTP_CONFIG_FILE", "ftp-config.json")

ENV_HOST = "FTP_HOST"
ENV_PORT = "FTP_PORT"
ENV_USER = "FTP_USER"
ENV_REMOTE_DIR = "FTP_REMOTE_DIR"
ENV_TLS = "FTP_TLS"
ENV_ENABLED = "FTP_ENABLED"

KEY_PASSWORD = "FTP_PASSWORD"  # M16 credentials family

ENV_HTTP_TIMEOUT = "REACHY_FTP_TIMEOUT_S"
DEFAULT_TIMEOUT_S = 12.0
DEFAULT_PORT = 21


# --- file-backed config helpers (slack.py / night_volume pattern) --------


def _read_config_file() -> dict:
    try:
        if CONFIG_FILE.exists():
            d = json.loads(CONFIG_FILE.read_text())
            if isinstance(d, dict):
                return d
    except Exception:
        log.debug("ftp: config file unreadable (non-fatal)", exc_info=True)
    return {}


def _write_config_file(d: dict) -> None:
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps(d, indent=2))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, CONFIG_FILE)
    except Exception:
        log.debug("ftp: config write failed (non-fatal)", exc_info=True)


def _pick(file_cfg: dict, file_key: str, env_var: str, default):
    if file_key in file_cfg and file_cfg[file_key] is not None:
        return file_cfg[file_key]
    env = os.environ.get(env_var)
    return env if env is not None else default


def _as_bool(raw) -> bool:
    return str(raw).strip().lower() not in ("0", "false", "no", "off", "")


def config() -> dict:
    """Effective plain config: file > env > defaults. Read per call."""
    f = _read_config_file()
    try:
        port = int(_pick(f, "port", ENV_PORT, DEFAULT_PORT) or DEFAULT_PORT)
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    return {
        "host": str(_pick(f, "host", ENV_HOST, "") or "").strip(),
        "port": port,
        "user": str(_pick(f, "user", ENV_USER, "") or "").strip(),
        "remote_dir": str(_pick(f, "remote_dir", ENV_REMOTE_DIR, ".") or ".").strip() or ".",
        "tls": _as_bool(_pick(f, "tls", ENV_TLS, "0")),
        "enabled": _as_bool(_pick(f, "enabled", ENV_ENABLED, "0")),
    }


def set_config(*, host: str | None = None, port: int | None = None,
               user: str | None = None, remote_dir: str | None = None,
               tls: bool | None = None, enabled: bool | None = None) -> dict:
    """WebUI write path for the plain (non-secret) config. Merges + returns the
    effective config."""
    d = _read_config_file()
    if host is not None:
        d["host"] = str(host).strip()
    if port is not None:
        try:
            d["port"] = int(port)
        except (TypeError, ValueError):
            pass
    if user is not None:
        d["user"] = str(user).strip()
    if remote_dir is not None:
        d["remote_dir"] = str(remote_dir).strip() or "."
    if tls is not None:
        d["tls"] = bool(tls)
    if enabled is not None:
        d["enabled"] = bool(enabled)
    _write_config_file(d)
    return config()


# --- secret access (masked) ----------------------------------------------


def _secret(key: str) -> str:
    val = os.environ.get(key)
    if val:
        return val
    return read_env_file().get(key, "") or ""


def _mask(value: str) -> dict:
    if not value:
        return {"set": False, "length": 0, "last4": ""}
    last4 = value[-4:] if len(value) >= 4 else ""
    return {"set": True, "length": len(value), "last4": last4}


def _timeout() -> float:
    raw = os.environ.get(ENV_HTTP_TIMEOUT)
    if raw is None:
        return DEFAULT_TIMEOUT_S
    try:
        t = float(raw)
        return t if t > 0 else DEFAULT_TIMEOUT_S
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S


# --- remote filename ------------------------------------------------------


def _safe_component(s: str) -> str:
    """A filesystem-safe path component (no separators / control chars)."""
    out = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in str(s))
    return out.strip("-") or "frame"


def remote_filename(event: dict) -> str:
    """Stable, collision-resistant remote name for a detection frame: the
    gallery entry id (already unique) plus the first label as a hint."""
    eid = _safe_component(event.get("id") or "frame")
    labels = event.get("labels") or []
    label = _safe_component(labels[0]) if labels else ""
    return f"reachy-{eid}{('-' + label) if label else ''}.jpg"


# --- frame bytes ----------------------------------------------------------


def _frame_bytes(event: dict) -> bytes | None:
    """The detection frame's JPEG bytes. Prefers inline ``jpeg`` on the event;
    otherwise reads it from the guard gallery by ``id``. None if unavailable."""
    data = event.get("jpeg")
    if isinstance(data, (bytes, bytearray)) and data:
        return bytes(data)
    eid = event.get("id")
    if not eid:
        return None
    try:
        from ..guard.gallery import GuardGallery
        return GuardGallery().read_image(eid)
    except Exception:  # noqa: BLE001
        log.debug("ftp: gallery read failed (non-fatal)", exc_info=True)
        return None


# --- the Integration ------------------------------------------------------


class FTPIntegration(Integration):
    """Outbound bridge: guard detection frame → FTP/FTPS upload."""

    key = "ftp"
    display_name = "FTP (detection frames)"
    event_types = ("detection",)

    # -- lifecycle ----------------------------------------------------------

    def is_configured(self) -> bool:
        cfg = config()
        return bool(cfg["host"] and cfg["user"] and _secret(KEY_PASSWORD))

    def is_enabled(self) -> bool:
        return bool(config()["enabled"])

    def set_enabled(self, enabled: bool) -> None:
        set_config(enabled=bool(enabled))

    # -- status / secrets for the WebUI ------------------------------------

    def secret_status(self) -> dict:
        return {KEY_PASSWORD: _mask(_secret(KEY_PASSWORD))}

    def status(self) -> dict[str, Any]:
        base = super().status()
        cfg = config()
        base.update({
            "host": cfg["host"],
            "port": cfg["port"],
            "user": cfg["user"],
            "remote_dir": cfg["remote_dir"],
            "tls": cfg["tls"],
            "secrets": self.secret_status(),
            "event_types": list(self.event_types),
        })
        return base

    # -- network seam (tests patch this) -----------------------------------

    def _connect(self) -> ftplib.FTP:
        """Open + log in to the server, returning a ready FTP/FTP_TLS handle.

        The SINGLE network seam — tests patch this to a fake so nothing touches a
        real server. Uses explicit FTPS (``prot_p``) when the tls toggle is on."""
        cfg = config()
        pw = _secret(KEY_PASSWORD)
        timeout = _timeout()
        if cfg["tls"]:
            ftp: ftplib.FTP = ftplib.FTP_TLS(timeout=timeout)
            ftp.connect(cfg["host"], cfg["port"])
            ftp.login(cfg["user"], pw)
            ftp.prot_p()  # secure the data channel
        else:
            ftp = ftplib.FTP(timeout=timeout)
            ftp.connect(cfg["host"], cfg["port"])
            ftp.login(cfg["user"], pw)
        return ftp

    # -- the upload path ----------------------------------------------------

    def upload_bytes(self, data: bytes, filename: str) -> dict:
        """Upload ``data`` as ``filename`` into the configured remote dir.
        Returns ``{ok, ...}``; never raises. Connects, optionally cwd's into the
        remote dir, STORs the bytes, quits."""
        from io import BytesIO
        cfg = config()
        ftp = None
        try:
            ftp = self._connect()
            rd = cfg["remote_dir"]
            if rd and rd not in (".", ""):
                try:
                    ftp.cwd(rd)
                except ftplib.error_perm:
                    # try to create the path (best-effort, single level deep)
                    try:
                        ftp.mkd(rd)
                        ftp.cwd(rd)
                    except Exception:  # noqa: BLE001
                        return {"ok": False, "error": f"remote_dir_unreachable: {rd}"}
            ftp.storbinary(f"STOR {filename}", BytesIO(data))
            return {"ok": True, "filename": filename, "bytes": len(data)}
        except Exception as e:  # noqa: BLE001 — transport/auth/perm all swallowed
            log.warning("ftp: upload failed (swallowed): %r", e)
            return {"ok": False, "error": f"exception: {e!r}"}
        finally:
            if ftp is not None:
                try:
                    ftp.quit()
                except Exception:  # noqa: BLE001
                    try:
                        ftp.close()
                    except Exception:  # noqa: BLE001
                        pass

    def send_test_upload(self) -> dict:
        """Operator-triggered test: upload a tiny marker file to prove the creds
        + path work, without waiting for a real detection. Real on a click;
        mocked in tests."""
        if not self.is_configured():
            return {"ok": False, "error": "not_configured"}
        payload = b"reachy ftp integration test\n"
        return self.upload_bytes(payload, "reachy-ftp-test.txt")

    def on_event(self, event: dict) -> None:
        """Upload one detection frame. Best-effort; never raises.

        No-ops instantly if not configured+enabled, if the event isn't a
        detection, or if the frame bytes can't be read."""
        try:
            if not (self.is_configured() and self.is_enabled()):
                return
            if not self.handles(event.get("type")):
                return
            data = _frame_bytes(event)
            if not data:
                log.debug("ftp: no frame bytes for event %s — skipping",
                          event.get("id"))
                return
            res = self.upload_bytes(data, remote_filename(event))
            if not res.get("ok"):
                log.warning("ftp: detection upload failed (swallowed): %s",
                            res.get("error"))
        except Exception:  # noqa: BLE001 — contract: never raise into the feed
            log.warning("ftp: on_event raised (swallowed)", exc_info=True)


# --- self-registration (import side-effect) ------------------------------

from . import registry as _registry  # noqa: E402

INSTANCE = FTPIntegration()
_registry.register(INSTANCE)

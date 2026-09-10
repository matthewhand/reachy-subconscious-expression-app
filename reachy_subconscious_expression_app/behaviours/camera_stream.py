"""Persistent camera-stream master switch — JPEG publish + optional RTSP.

The kiosk HUD Stream button writes this file. The guardian re-reads it live
and keeps publishing camera JPEGs even when no browser tab is open. When
ffmpeg is available we also advertise an RTSP URL (``rtsp://<host>:8554/live``)
fed from the same JPEG contract, so VLC / Home Assistant can subscribe
without the WebUI.

Default ON (missing file == on) so glance still shows the camera unless the
operator turns it off. Off stops extra capture ticks and the RTSP publisher.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("camera_stream")

CAMERA_STREAM_FILE: Path = persistent_path(
    "REACHY_CAMERA_STREAM_FILE", "camera-stream")

RTSP_PORT_DEFAULT = 8554
RTSP_PATH = "live"
_PID_FILE = Path(os.environ.get("REACHY_RTSP_PID_FILE", "/tmp/reachy-rtsp.pid"))
_lock = threading.Lock()
_proc: subprocess.Popen | None = None


def enabled() -> bool:
    """Whether the operator wants a live camera stream. Default ON."""
    try:
        raw = CAMERA_STREAM_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:
        log.debug("camera_stream enabled() read failed; defaulting on", exc_info=True)
        return True
    return raw not in ("off", "0", "false", "no")


def set_enabled(value: bool) -> None:
    """Persist the toggle. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    CAMERA_STREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CAMERA_STREAM_FILE.with_suffix(
        CAMERA_STREAM_FILE.suffix + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, CAMERA_STREAM_FILE)
    log.info("camera_stream set to %s", v)
    if value:
        ensure_publisher()
    else:
        stop_publisher()


def rtsp_port() -> int:
    try:
        p = int(os.environ.get("REACHY_RTSP_PORT", str(RTSP_PORT_DEFAULT)))
    except (TypeError, ValueError):
        p = RTSP_PORT_DEFAULT
    return p if p > 0 else RTSP_PORT_DEFAULT


def rtsp_url() -> str:
    host = (os.environ.get("REACHY_RTSP_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    return f"rtsp://{host}:{rtsp_port()}/{RTSP_PATH}"


def ffmpeg_bin() -> str | None:
    return shutil.which("ffmpeg")


def publisher_running() -> bool:
    proc = _proc
    if proc is not None and proc.poll() is None:
        return True
    pid = _read_pid()
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def status() -> dict:
    on = enabled()
    running = publisher_running() if on else False
    ff = ffmpeg_bin()
    out: dict = {
        "enabled": on,
        "rtsp_url": rtsp_url() if on else None,
        "rtsp_running": running,
    }
    if on and not ff:
        out["rtsp_error"] = "ffmpeg not installed — JPEG / MJPEG still publish"
    elif on and ff and not running:
        out["rtsp_error"] = "rtsp publisher not running (waiting for a camera frame)"
    return out


def ensure_publisher() -> None:
    """Start or stop the RTSP publisher to match :func:`enabled`."""
    if not enabled():
        stop_publisher()
        return
    start_publisher()


def start_publisher() -> None:
    """Best-effort ffmpeg RTSP listen, fed from the live JPEG contract."""
    global _proc
    if not enabled():
        return
    ff = ffmpeg_bin()
    if not ff:
        return
    try:
        from ..core import live_contracts
        frame = live_contracts.camera_frame_file()
    except Exception:
        log.debug("camera_stream: no frame path", exc_info=True)
        return
    if not frame.exists() or frame.stat().st_size < 32:
        return
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return
        _kill_stale()
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-f", "image2", "-loop", "1", "-update", "1",
            "-framerate", "5", "-i", str(frame),
            "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-g", "10", "-bf", "0",
            "-f", "rtsp", "-rtsp_transport", "tcp", "-rtsp_flags", "listen",
            rtsp_url(),
        ]
        try:
            _proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            _write_pid(_proc.pid)
            log.info("camera_stream RTSP publisher pid=%s url=%s", _proc.pid, rtsp_url())
        except Exception:
            _proc = None
            log.debug("camera_stream ffmpeg start failed", exc_info=True)


def stop_publisher() -> None:
    global _proc
    with _lock:
        proc = _proc
        _proc = None
        if proc is not None and proc.poll() is None:
            _terminate(proc)
        _kill_stale()
        try:
            _PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass


def _read_pid() -> int | None:
    try:
        raw = _PID_FILE.read_text().strip()
        pid = int(raw)
        return pid if pid > 1 else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def _write_pid(pid: int) -> None:
    try:
        _PID_FILE.write_text(str(int(pid)), encoding="ascii")
    except Exception:
        log.debug("camera_stream pid write failed", exc_info=True)


def _terminate(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception:
        log.debug("camera_stream ffmpeg stop failed", exc_info=True)


def _kill_stale() -> None:
    pid = _read_pid()
    if pid is None:
        return
    if _proc is not None and _proc.pid == pid and _proc.poll() is None:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    try:
        os.kill(pid, 0)
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass

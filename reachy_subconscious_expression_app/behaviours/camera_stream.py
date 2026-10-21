"""Persistent camera-stream master switch — JPEG publish + optional RTSP.

The kiosk HUD Stream button writes this file. The guardian re-reads it live
and keeps publishing camera JPEGs even when no browser tab is open. An
in-repo RTSP publisher (``python -m …rtsp_publisher``, never PATH ffmpeg)
advertises ``rtsp://<host>:8554/live`` so VLC / Home Assistant can subscribe
without the WebUI. Sleep writes ``0.2`` to the fps file so the publisher
re-sends the last live JPEG (or one cached dark frame) every 5 s.

Default ON (missing file == on) so glance still shows the camera unless the
operator turns it off. Off stops extra capture ticks and the RTSP publisher.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("camera_stream")

CAMERA_STREAM_FILE: Path = persistent_path(
    "REACHY_CAMERA_STREAM_FILE", "camera-stream")

RTSP_PORT_DEFAULT = 8554
RTSP_PATH = "live"
# Sleep keepalive: 5.0 s (0.2 fps). Slowest in the REQ 2–5 s band.
# Typical ffmpeg / Home Assistant ``stimeout`` is 5 s; PLAY sends a
# frame immediately so the first packet beats that timeout, then each
# 5 s resend resets it. Faster keepalives would only add CPU.
RTSP_SLEEP_INTERVAL_S = 5.0
RTSP_SLEEP_FPS = 0.2
RTSP_IDLE_FPS = 1
RTSP_ACTIVE_FPS = 5
_FPS_MIN = RTSP_SLEEP_FPS
_FPS_MAX = 15.0
PUBLISHER_MODULE = (
    "reachy_subconscious_expression_app.behaviours.rtsp_publisher"
)
_PID_FILE = Path(os.environ.get("REACHY_RTSP_PID_FILE", "/tmp/reachy-rtsp.pid"))
_FPS_FILE = Path(os.environ.get("REACHY_RTSP_FPS_FILE", "/tmp/reachy-rtsp-fps"))
_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_publish_fps = RTSP_ACTIVE_FPS
_live_viewers = 0
_live_view_until = 0.0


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


def publish_fps() -> float:
    """Current RTSP re-publish rate (issue #111 / #116 / #129)."""
    return _publish_fps


def _clamp_publish_fps(fps) -> float:
    try:
        fps = float(fps)
    except (TypeError, ValueError):
        return float(RTSP_ACTIVE_FPS)
    if fps != fps:
        return float(RTSP_ACTIVE_FPS)
    if fps <= 0:
        fps = float(RTSP_IDLE_FPS)
    return max(_FPS_MIN, min(_FPS_MAX, fps))


def _format_fps(fps: float) -> str:
    return "%g" % float(fps)


def _write_fps_file(fps: float) -> None:
    try:
        _FPS_FILE.write_text(_format_fps(fps), encoding="ascii")
    except Exception:
        log.debug("camera_stream fps write failed", exc_info=True)


def set_publish_fps(fps: float) -> bool:
    """Set the RTSP re-publish rate. The running publisher re-reads the fps file.

    Sleep writes ``0.2`` (5 s keepalive). Statue writes ``1``. Awake writes ``5``.
    """
    global _publish_fps
    fps = _clamp_publish_fps(fps)
    if fps == _publish_fps:
        return False
    _write_fps_file(fps)
    _publish_fps = fps
    return True


def live_view_active() -> bool:
    """True while a WebUI MJPEG viewer is connected or a short lease is live."""
    with _lock:
        if _live_viewers > 0:
            return True
    return time.monotonic() < _live_view_until


def note_live_view(ttl_s: float = 15.0) -> None:
    """Keep the active RTSP rate for ``ttl_s`` after an explicit live view."""
    global _live_view_until
    try:
        ttl_s = float(ttl_s)
    except (TypeError, ValueError):
        ttl_s = 15.0
    _live_view_until = time.monotonic() + max(0.0, ttl_s)


@contextmanager
def live_viewer():
    """Count one connected live viewer (MJPEG /camera/stream.mjpg)."""
    global _live_viewers
    with _lock:
        _live_viewers += 1
    try:
        yield
    finally:
        with _lock:
            _live_viewers = max(0, _live_viewers - 1)


def _reset_live_view_for_tests() -> None:
    global _live_viewers, _live_view_until, _publish_fps
    _live_viewers = 0
    _live_view_until = 0.0
    _publish_fps = RTSP_ACTIVE_FPS


def status() -> dict:
    on = enabled()
    running = publisher_running() if on else False
    out: dict = {
        "enabled": on,
        "rtsp_url": rtsp_url() if on else None,
        "rtsp_running": running,
        "rtsp_fps": publish_fps() if on else None,
    }
    if on and not running:
        out["rtsp_error"] = "rtsp publisher not running"
    return out


def ensure_publisher() -> None:
    """Start or stop the RTSP publisher to match :func:`enabled`."""
    if not enabled():
        stop_publisher()
        return
    start_publisher()


def publisher_cmd(frame: Path) -> list[str]:
    """argv for the in-repo publisher. Never PATH ffmpeg (issue #116)."""
    host = (os.environ.get("REACHY_RTSP_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    return [
        sys.executable, "-m", PUBLISHER_MODULE,
        "--frame", str(frame),
        "--host", host,
        "--port", str(rtsp_port()),
        "--path", RTSP_PATH,
        "--fps", _format_fps(publish_fps()),
        "--fps-file", str(_FPS_FILE),
    ]


def start_publisher() -> None:
    """Best-effort in-repo RTSP listen, fed from the live JPEG contract."""
    global _proc
    if not enabled():
        return
    try:
        from ..core import live_contracts
        frame = live_contracts.camera_frame_file()
    except Exception:
        log.debug("camera_stream: no frame path", exc_info=True)
        return
    # Sleep may start with no prior JPEG; the publisher holds the last
    # live frame or one cached dark frame (issue #129).
    _write_fps_file(publish_fps())
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return
        _kill_stale()
        cmd = publisher_cmd(frame)
        try:
            _proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            _write_pid(_proc.pid)
            log.info(
                "camera_stream RTSP publisher pid=%s module=%s url=%s fps=%s",
                _proc.pid, PUBLISHER_MODULE, rtsp_url(), publish_fps(),
            )
        except Exception:
            _proc = None
            log.debug("camera_stream publisher start failed", exc_info=True)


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
        log.debug("camera_stream publisher stop failed", exc_info=True)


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

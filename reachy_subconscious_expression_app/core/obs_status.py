"""Issue #205: in-memory observability counters for the Health card (/health/panel).

Lives inside the guardian (folded app) process. Every hook is O(1): a dict
write or a deque append. Nothing here touches disk; the last five turns
(heard text + reply text) live only in a ``deque(maxlen=5)`` and vanish on
restart.

The WebUI reads a snapshot over a Unix socket (owner-only 0600, no TCP
port). The socket thread sits blocked in ``accept()`` and does no work
until a browser has the pane open and polls it.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

TURN_RING = 5
TEXT_MAX = 160
SOCKET_ENV = "REACHY_OBS_SOCKET"
LABEL_ENV = "REACHY_PIPECAT_LABEL"

_lock = threading.Lock()
_turns: collections.deque[dict[str, Any]] = collections.deque(maxlen=TURN_RING)
_counters: dict[str, float] = {}
_session: dict[str, Any] = {"state": "closed", "connected_at": None,
                            "chat_started_at": None}
_flags: dict[str, Any] = {}
_pending_reply: dict[str, list[str]] = {}
# One reply source per turn, best first (RTVI sends several copies).
REPLY_PRIORITY = ("bot-llm-text", "bot-transcription", "bot-tts-text", "local")
_server_started = False
_server_lock = threading.Lock()


def socket_path() -> Path:
    env = os.environ.get(SOCKET_ENV, "").strip()
    if env:
        return Path(env)
    return Path(f"/tmp/reachy-obs-{os.getuid()}.sock")


def _clip(text: Any) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= TEXT_MAX else s[: TEXT_MAX - 1] + "…"


def pipecat_label() -> str:
    """Operator label for the Pipecat server (never the URL or host)."""
    return _clip(os.environ.get(LABEL_ENV, "").strip())[:24] or "default"


# ---------- hooks (called from the hot path; keep them O(1)) -------------

def bump(name: str, n: float = 1) -> None:
    with _lock:
        _counters[name] = _counters.get(name, 0) + n


def set_flag(name: str, value: Any) -> None:
    with _lock:
        _flags[name] = value
        _flags[name + "_at"] = time.time()


def note_session_state(state: str, now: float | None = None) -> None:
    t = time.time() if now is None else now
    with _lock:
        _session["state"] = str(state)
        if state == "connected":
            _session["connected_at"] = t


def note_chat_start(now: float | None = None) -> None:
    """A new chat: reset per-chat counters (drops, reconnects, audio)."""
    t = time.time() if now is None else now
    with _lock:
        _session["chat_started_at"] = t
        for k in [k for k in _counters if k.startswith("chat_")]:
            _counters.pop(k, None)


_last_reply_done_mono: list[float] = [0.0]
_pending_heard: list[str] = []


def note_reply_done(mono_t: float, rx_s: float, played_s: float,
                    skipped_s: float) -> None:
    """End of one reply burst (ReplyAudioMeter): add audio seconds."""
    with _lock:
        _last_reply_done_mono[0] = float(mono_t)
        for k, v in (("chat_reply_rx_s", rx_s), ("chat_reply_played_s", played_s),
                     ("chat_reply_skipped_s", skipped_s)):
            _counters[k] = _counters.get(k, 0.0) + float(v or 0.0)


def last_reply_done_mono() -> float:
    with _lock:
        return _last_reply_done_mono[0]


def note_heard_text(text: str) -> None:
    with _lock:
        _pending_heard[:] = [str(text or "")]


def note_reply_text(fragment: str, kind: str = "local") -> None:
    with _lock:
        parts = _pending_reply.setdefault(kind, [])
        if sum(len(p) for p in parts) < TEXT_MAX:
            parts.append(str(fragment or ""))


def _take_reply() -> str:
    for kind in REPLY_PRIORITY:
        if _pending_reply.get(kind):
            text = "".join(_pending_reply[kind])
            _pending_reply.clear()
            return text
    _pending_reply.clear()
    return ""


def record_turn(*, heard: str = "", reply: str = "", stt_s: float | None = None,
                llm_ttft_s: float | None = None, first_audio_s: float | None = None,
                total_s: float | None = None, error: str | None = None,
                ended_at: float | None = None) -> None:
    def r(v: float | None) -> float | None:
        return None if v is None else round(float(v), 3)
    with _lock:
        text = reply or _take_reply()
        heard = heard or (_pending_heard[0] if _pending_heard else "")
        _pending_heard.clear()
        _turns.append({
            "at": time.time() if ended_at is None else ended_at,
            "heard": _clip(heard),
            "reply": _clip(text),
            "stt_s": r(stt_s),
            "llm_ttft_s": r(llm_ttft_s),
            "first_audio_s": r(first_audio_s),
            "total_s": r(total_s),
            "ok": not error,
            "error": _clip(error) if error else None,
        })


def snapshot(now: float | None = None) -> dict[str, Any]:
    t = time.time() if now is None else now
    with _lock:
        c = dict(_counters)
        s = dict(_session)
        turns = list(_turns)[::-1]
        flags = dict(_flags)
    connected = s["state"] == "connected"
    return {
        "ts": t,
        "pipecat": {
            "label": pipecat_label(),
            "state": s["state"],
            "connected": connected,
            "connected_at": s["connected_at"] if connected else None,
            "connected_for_s": (round(t - s["connected_at"], 1)
                                if connected and s["connected_at"] else None),
            "chat_started_at": s["chat_started_at"],
            "session_age_s": (round(t - s["chat_started_at"], 1)
                              if s["chat_started_at"] else None),
            "drops": int(c.get("chat_drops", 0)),
            "reconnects": int(c.get("chat_reconnects", 0)),
            "drops_total": int(c.get("drops", 0)),
        },
        "audio": {
            "mic_resyncs": int(c.get("chat_mic_resyncs", 0)),
            "mic_dropped_speech_ms": int(c.get("chat_mic_dropped_speech_ms", 0)),
            "speaker_underruns": (int(c["chat_speaker_underruns"])
                                  if "chat_speaker_underruns" in c else None),
            "reply_rx_s": round(c.get("chat_reply_rx_s", 0.0), 2),
            "reply_played_s": round(c.get("chat_reply_played_s", 0.0), 2),
            "reply_skipped_s": round(c.get("chat_reply_skipped_s", 0.0), 2),
        },
        "antenna_torque": flags.get("antenna_torque"),
        "turns": turns,
    }


def reset_for_tests() -> None:
    with _lock:
        _turns.clear()
        _counters.clear()
        _flags.clear()
        _pending_reply.clear()
        _pending_heard.clear()
        _last_reply_done_mono[0] = 0.0
        _session.update(state="closed", connected_at=None, chat_started_at=None)


# ---------- read-only socket ----------------------------------------------

def _serve(sock: socket.socket) -> None:
    while True:
        try:
            conn, _ = sock.accept()  # blocks: zero CPU while nobody polls
        except OSError:
            return
        try:
            conn.settimeout(1.0)
            conn.sendall(json.dumps(snapshot()).encode())
        except Exception:
            log.debug("obs socket write failed", exc_info=True)
        finally:
            try:
                conn.close()
            except Exception:
                pass


def start_server(path: Path | None = None) -> bool:
    """Bind the owner-only snapshot socket once per process. Never raises."""
    global _server_started
    with _server_lock:
        if _server_started:
            return True
        p = path or socket_path()
        try:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old = os.umask(0o177)
            try:
                sock.bind(str(p))
            finally:
                os.umask(old)
            os.chmod(p, 0o600)
            sock.listen(4)
        except Exception:
            log.warning("obs status socket unavailable", exc_info=True)
            return False
        threading.Thread(target=_serve, args=(sock,), name="obs-status",
                         daemon=True).start()
        _server_started = True
        return True


def read_snapshot(path: Path | None = None, timeout: float = 0.5) -> dict | None:
    """WebUI side: fetch one snapshot. None when the guardian is not serving."""
    p = path or socket_path()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(p))
            chunks = []
            while True:
                b = s.recv(65536)
                if not b:
                    break
                chunks.append(b)
        data = json.loads(b"".join(chunks).decode())
        return data if isinstance(data, dict) else None
    except Exception:
        return None

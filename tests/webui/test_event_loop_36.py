"""Issue #36: blocking work in async WebUI routes freezes the event loop.

A single loop thread serves every HTTP request and WebSocket. ``time.sleep``
or ``subprocess.run`` inside an ``async def`` pins e-stop and ``/ws/state``.
The responsiveness tests hit a real uvicorn so ``/health`` shares that loop.
"""

from __future__ import annotations

import ast
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest

import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.core import live_contracts as lc

_ROUTERS = (
    Path(__file__).resolve().parents[2]
    / "reachy_subconscious_expression_app" / "webui" / "routers"
)


def _blocking_calls_in_async_defs(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[str] = []
    for node in tree.body:
        hits.extend(_scan_async(node, path.name))
    return hits


def _scan_async(node: ast.AST, filename: str) -> list[str]:
    hits: list[str] = []
    if isinstance(node, ast.AsyncFunctionDef):
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                qual = f"{func.value.id}.{func.attr}"
                if qual in {"time.sleep", "subprocess.run"}:
                    hits.append(f"{filename}:{child.lineno}:{qual}")
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            hits.extend(_scan_async(child, filename))
    return hits


def test_no_blocking_sleep_or_subprocess_in_async_router_handlers():
    """DoD: no time.sleep / subprocess.run in any async def in webui/routers/."""
    assert _ROUTERS.is_dir(), _ROUTERS
    found: list[str] = []
    for path in sorted(_ROUTERS.glob("*.py")):
        found.extend(_blocking_calls_in_async_defs(path))
    assert found == [], "blocking call on the event loop: " + ", ".join(found)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def live_ui():
    """One uvicorn on a side thread — the same shared loop as production."""
    from uvicorn import Config, Server

    port = _free_port()
    srv = Server(Config(
        app=server.app, host="127.0.0.1", port=port,
        log_level="warning", loop="asyncio",
    ))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        srv.should_exit = True
        raise RuntimeError("webui did not start")
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(timeout=3)


def test_health_returns_while_network_test_is_still_running(
    live_ui, monkeypatch, tmp_path,
):
    """DoD: /health stays responsive while /voice/network/test blocks."""
    import reachy_subconscious_expression_app.tts.audio_sink as audio_sink
    import reachy_subconscious_expression_app.tts.engines as tts
    import reachy_subconscious_expression_app.tts.gate as tts_gate

    gate = tmp_path / "tts-on"
    gate.write_text("on")
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", gate)

    wav = tmp_path / "out.wav"
    wav.write_bytes(b"RIFFFAKE")

    class _FakeEngine:
        engine_id = "network"

        def is_available(self):
            return True

        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return wav

    monkeypatch.setitem(tts.ENGINES, "network", _FakeEngine())

    started = threading.Event()
    release = threading.Event()

    class _SlowSink:
        def play_blocking(self, path):
            started.set()
            release.wait(timeout=5)
            return True

    monkeypatch.setattr(audio_sink, "get_sink", lambda: _SlowSink())

    errors: list[BaseException] = []

    def _speak():
        try:
            httpx.post(
                f"{live_ui}/voice/network/test",
                json={"text": "loop check"}, timeout=8,
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=_speak, daemon=True)
    t.start()
    assert started.wait(timeout=3), "play_blocking never started"
    t0 = time.monotonic()
    try:
        health = httpx.get(f"{live_ui}/health", timeout=0.4)
    except httpx.TimeoutException as exc:
        release.set()
        t.join(timeout=3)
        raise AssertionError("/health blocked while network/test held the loop") from exc
    elapsed = time.monotonic() - t0
    release.set()
    t.join(timeout=3)
    assert errors == []
    assert health.status_code == 200, health.text
    assert health.json()["ok"] is True
    assert elapsed < 0.4, f"/health blocked for {elapsed:.2f}s"


def test_two_concurrent_look_at_waits_keep_their_own_result(live_ui, monkeypatch):
    """DoD: two concurrent /look_at?wait=1 calls each receive their own result."""

    def _write(verb, arg=None):
        def _later():
            time.sleep(0.15)
            lc.write_look_at_result({
                "ok": True, "reason": "centered", "status": "done",
                "query": arg,
            })
        threading.Thread(target=_later, daemon=True).start()
        return True

    monkeypatch.setattr(lc, "write_guardian_request", _write)

    out: dict[str, dict] = {}
    errors: list[BaseException] = []

    def _look(query: str) -> None:
        try:
            r = httpx.post(
                f"{live_ui}/look_at?wait=1",
                json={"query": query}, timeout=4,
            )
            out[query] = r.json()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    ta = threading.Thread(target=_look, args=("cat",), daemon=True)
    tb = threading.Thread(target=_look, args=("dog",), daemon=True)
    ta.start()
    tb.start()
    ta.join(timeout=4)
    tb.join(timeout=4)
    assert errors == []
    assert out["cat"]["query"] == "cat"
    assert out["dog"]["query"] == "dog"
    assert out["cat"]["reason"] == "centered"
    assert out["dog"]["reason"] == "centered"

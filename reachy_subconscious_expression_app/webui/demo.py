"""Standalone WebUI preview with app-local state and an explicit route set."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .lab_catalog import EXPERIMENTS

HERE = Path(__file__).resolve().parent
POSTERS = HERE / "static" / "mode-poses"
ACTIVE_MODES = ("statue", "animated", "chat")
LAB_PAGES = ("index", "deck", "rhythm", "moodpad", "copilot")


def enabled() -> bool:
    return os.environ.get("REACHY_DEMO", "").strip().lower() in {"1", "true", "yes", "on"}


class EnabledBody(BaseModel):
    enabled: bool


class VolumeBody(BaseModel):
    volume_pct: int = Field(ge=0, le=100)


class PowerBody(BaseModel):
    override: Literal["auto", "ac", "battery"]


@dataclass
class DemoRobot:
    mode: str = "statue"
    estop: bool = False
    listening: bool = True
    chat_enabled: bool = True
    camera_on: bool = True
    volume: int = 35
    power: str = "auto"

    @property
    def glance_mode(self) -> str:
        return "active" if self.mode in ACTIVE_MODES else self.mode

    def state(self) -> dict:
        sleeping = self.mode == "sleep"
        chatting = self.mode == "chat"
        lifecycle = "SLEEPING" if sleeping else "LISTENING" if chatting else "IDLE"
        guard = self.mode == "guard"
        now = datetime.now(timezone.utc)
        return {
            "demo": True,
            "mode": self.mode,
            "ts": now.isoformat(),
            "guardian": {
                "state": lifecycle, "online": True, "liveness": "live",
                "updated_at": now.timestamp(), "guard_mode_engaged": guard,
                "sleep_locked": False, "motor_estop": self.estop,
                "wake_word_armed": self.listening and not (self.estop or chatting),
            },
            "signals": {"current_state": lifecycle, "guard_mode_engaged": guard},
            "subconscious": {"motors_at_rest": sleeping or self.estop},
            "conscious": {"alive": chatting, "session_id": "demo" if chatting else None},
            "header": {
                "processing_scope": "device",
                "camera_stream": self.camera(),
                "audio": {"speakers_muted": self.volume == 0, "animation_sound_enabled": False},
            },
            "processing_scope": "device",
            "transcript": [],
        }

    def camera(self) -> dict:
        return {"enabled": self.camera_on, "rtsp_url": None}

    def volume_status(self) -> dict:
        return {"volume_pct": self.volume, "speakers_muted": self.volume == 0}

    def power_status(self) -> dict:
        return {"override": self.power, "source": self.power, "detector": "demo", "profile": {}}


async def _wake_options(request: Request) -> dict[str, list[str]]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    if content_type != "application/x-www-form-urlencoded":
        return {}
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024:
            raise HTTPException(status_code=413, detail="Demo wake payload too large")
        body.extend(chunk)
    return parse_qs(body.decode("ascii", errors="replace"))


def create_app() -> FastAPI:
    """Build the demo without importing or mounting the live WebUI."""
    app = FastAPI(title="Reachy demo", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    robot = DemoRobot()

    def render(request: Request, name: str, **context) -> HTMLResponse:
        return templates.TemplateResponse(
            request, f"{name}.html", {
                "demo_mode": True,
                "page": name,
                "page_label": name.replace("/", " · ").title(),
                "in_settings": name == "settings",
                "is_simple_live": name == "glance",
                "routing": [], "personas": [], "armed": [],
                **context,
            },
        )

    @app.get("/", response_class=HTMLResponse)
    @app.get("/glance", response_class=HTMLResponse)
    async def glance(request: Request, mode: str = "") -> HTMLResponse:
        live = robot.glance_mode
        pinned = mode in ("active", "sleep", "guard", "puppet")
        return render(
            request, "glance", initial_mode=mode if pinned else live,
            initial_live_mode=live, mode_pinned=pinned,
            catalog={"dances": [], "emotions": [], "degraded": True, "counts": {}},
        )

    @app.get("/settings", response_class=HTMLResponse)
    async def settings(request: Request) -> HTMLResponse:
        return render(request, "settings", vision_llm={
            "configured": False, "enabled": False, "key_set": False,
            "key_last4": None, "url": "", "model": "",
        }, env_path="Demo settings are in memory")

    @app.get("/diary", response_class=HTMLResponse)
    async def diary(request: Request) -> HTMLResponse:
        return render(request, "diary")

    @app.get("/lab", response_class=HTMLResponse)
    @app.get("/lab/{page}", response_class=HTMLResponse)
    async def lab(request: Request, page: str = "index") -> HTMLResponse:
        if page not in LAB_PAGES:
            raise HTTPException(status_code=404)
        return render(request, f"lab/{page}", lab_experiments=EXPERIMENTS)

    @app.get("/state")
    async def state() -> dict:
        return robot.state()

    async def feed(websocket: WebSocket, snapshot) -> None:
        await websocket.accept()
        try:
            while True:
                await websocket.send_json(snapshot())
                try:
                    message = await asyncio.wait_for(websocket.receive(), timeout=1)
                except TimeoutError:
                    continue
                if message["type"] != "websocket.disconnect":
                    await websocket.close(code=1008)
                break
        except WebSocketDisconnect:
            pass

    @app.websocket("/ws/state")
    async def ws_state(websocket: WebSocket) -> None:
        await feed(websocket, robot.state)

    @app.websocket("/ws/joints")
    async def ws_joints(websocket: WebSocket) -> None:
        await feed(websocket, lambda: {
            "joint_positions": None,
            "motors_off": robot.estop or robot.mode == "sleep",
            "demo": True,
        })

    @app.get("/camera/latest.jpg")
    @app.get("/camera/stream.mjpg")
    @app.get("/guard/stream")
    async def poster(request: Request) -> FileResponse:
        if not robot.camera_on or (request.url.path == "/guard/stream" and robot.mode != "guard"):
            raise HTTPException(status_code=403, detail="Demo camera is off")
        kind = robot.mode if robot.mode in ("sleep", "guard") else "active"
        return FileResponse(POSTERS / f"{kind}.jpg", media_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    @app.get("/camera/latest")
    @app.post("/camera/capture")
    async def camera_status() -> dict:
        return {"ok": robot.camera_on, "present": robot.camera_on,
                "url": "/camera/latest.jpg", "demo": True}

    @app.get("/camera/stream")
    async def get_camera() -> dict:
        return robot.camera()

    @app.post("/camera/stream")
    async def set_camera(body: EnabledBody) -> dict:
        robot.camera_on = body.enabled
        return {"ok": True, "demo": True, **robot.camera()}

    @app.get("/guard/status")
    async def guard_status() -> dict:
        return {"ok": True, "engaged": robot.mode == "guard", "demo": True}

    @app.post("/sleep")
    async def sleep() -> dict:
        robot.mode = "sleep"
        return {"ok": True, "demo": True}

    @app.post("/wake")
    async def wake(request: Request):
        options = await _wake_options(request)
        if robot.estop:
            return JSONResponse({"ok": False, "demo": True, "error": "E-stop is latched"}, status_code=409)
        mode = options.get("pad_view", ["statue"])[0]
        if mode not in ACTIVE_MODES:
            mode = "statue"
        if options.get("conversation") == ["true"] and robot.chat_enabled:
            mode = "chat"
        robot.mode = mode if mode != "chat" or robot.chat_enabled else "statue"
        return {"ok": True, "demo": True}

    @app.post("/guard/enter")
    async def guard_enter():
        if robot.estop:
            return JSONResponse({"ok": False, "demo": True, "error": "E-stop is latched"}, status_code=409)
        robot.mode = "guard"
        return {"ok": True, "demo": True}

    @app.post("/guard/exit")
    @app.post("/control/terminate_conversation")
    async def leave_mode(request: Request) -> dict:
        target = "guard" if request.url.path == "/guard/exit" else "chat"
        if robot.mode == target:
            robot.mode = "statue"
        return {"ok": True, "demo": True}

    @app.post("/control/terminate_motors")
    async def stop() -> dict:
        robot.estop = True
        robot.mode = "sleep"
        return {"ok": True, "demo": True}

    @app.post("/control/enable_motors")
    async def clear_estop() -> dict:
        robot.estop = False
        return {"ok": True, "demo": True}

    @app.get("/control/conversation")
    async def conversation() -> dict:
        return {"enabled": robot.chat_enabled}

    @app.post("/control/conversation")
    async def set_conversation(body: EnabledBody) -> dict:
        robot.chat_enabled = body.enabled
        if not body.enabled and robot.mode == "chat":
            robot.mode = "statue"
        return {"ok": True, "demo": True, "enabled": body.enabled}

    @app.get("/listening")
    async def listening() -> dict:
        armed = robot.state()["guardian"]["wake_word_armed"]
        return {"enabled": robot.listening, "armed": armed}

    @app.post("/listening")
    async def set_listening(body: EnabledBody) -> dict:
        robot.listening = body.enabled
        return {"ok": True, "demo": True, **await listening()}

    @app.get("/audio/volume")
    async def volume() -> dict:
        return robot.volume_status()

    @app.post("/audio/volume")
    async def set_volume(body: VolumeBody) -> dict:
        robot.volume = body.volume_pct
        return {"ok": True, "demo": True, **robot.volume_status()}

    @app.get("/power")
    async def power() -> dict:
        return robot.power_status()

    @app.post("/power")
    async def set_power(body: PowerBody) -> dict:
        robot.power = body.override
        return {"ok": True, "demo": True, **robot.power_status()}

    # The templates poll these feeds even when the demo has no data for them.
    read_only = {
        "/ambient_noise/history": {"count": 0, "samples": [], "thresholds": {}},
        "/camera/detections": {"enabled": False, "detections": []},
        "/config": {"settings": []},
        "/config/processing_scope": {"value": {"scope": "device"}},
        "/control/pose": {"ok": False},
        "/diary/data": {"count": 0, "entries": []},
        "/diary/summary": {"rows": []},
        "/guard/latest_capture": {"present": False},
        "/guard/gallery": {"count": 0, "total_on_disk": 0, "entries": []},
        "/guard/panorama/sessions": {"count": 0, "sessions": []},
        "/night_volume": {"enabled": False, "start": "22:00", "end": "07:00", "volume_pct": 15},
        "/notify/expression": {"enabled": False},
        "/notify/pending": {"items": []},
        "/notify/quiet": {"active": False},
        "/personas/current": {"id": "demo", "name": "Demo"},
        "/personas/list": {"personas": []},
        "/primitives": {"dances": [], "emotions": []},
        "/robot-3d/mesh-index": {"files": []},
        "/urgent_media": {"entities": []},
        "/wake_words/armed": {"armed": [], "installed": []},
    }

    @app.get("/{path:path}", include_in_schema=False)
    async def empty_feed(request: Request) -> dict:
        payload = read_only.get(request.url.path)
        if payload is None:
            raise HTTPException(status_code=404, detail="Unavailable in the demo")
        return payload

    return app

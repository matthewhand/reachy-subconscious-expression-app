"""FastAPI server for the Reachy Subconscious Expression WebUI.

Six tabs: overview, wake_words, backends, tools, prompts, signals.
Sidecar — does not modify the conv app. Reads-mostly in M2; writes for the
prompts tab. Live updates come over /ws/state once M5+ writes real state.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import state_source as src


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
)
log = logging.getLogger("webui")

HERE = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(HERE / "templates"))
STATIC = HERE / "static"

app = FastAPI(title="Reachy Subconscious Expression")
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ---------- helpers -------------------------------------------------------

NAV = [
    ("overview", "Overview"),
    ("wake_words", "Wake words"),
    ("backends", "Backends"),
    ("voice", "Voice"),
    ("personas", "Personas"),
    ("tools", "Tools"),
    ("prompts", "Prompts"),
    ("mcp_bridges", "MCP Bridges"),
    ("signals", "Signals"),
]


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    ctx.setdefault("nav", NAV)
    ctx.setdefault("page", template)
    return TEMPLATES.TemplateResponse(request, f"{template}.html", ctx)


# ---------- routes --------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def root(request: Request) -> HTMLResponse:
    return RedirectResponse(url="/overview", status_code=307)


@app.get("/overview", response_class=HTMLResponse)
async def overview(request: Request) -> HTMLResponse:
    return _render(
        request, "overview",
        milestones=src.milestones_from_status(),
        current=src.current_milestone(),
        legend=src.status_legend(),
    )


@app.get("/wake_words", response_class=HTMLResponse)
async def wake_words(request: Request) -> HTMLResponse:
    return _render(request, "wake_words", words=src.wake_words())


@app.get("/backends", response_class=HTMLResponse)
async def backends(request: Request) -> HTMLResponse:
    return _render(request, "backends", backends=src.backends())


@app.get("/tools", response_class=HTMLResponse)
async def tools(request: Request) -> HTMLResponse:
    return _render(request, "tools", tools=src.tools_by_thread())


@app.get("/prompts", response_class=HTMLResponse)
async def prompts(request: Request) -> HTMLResponse:
    return _render(request, "prompts", prompts=src.prompts())


@app.post("/prompts/save")
async def save_prompt(name: str = Form(...), text: str = Form(...)) -> JSONResponse:
    """Persist a prompt edit. `name` is one of the Prompt.name values."""
    for p in src.prompts():
        if p.name == name:
            try:
                p.path.parent.mkdir(parents=True, exist_ok=True)
                p.path.write_text(text)
                log.info("prompt %r saved (%d bytes)", name, len(text))
                return JSONResponse({"ok": True, "bytes": len(text)})
            except Exception as e:
                log.exception("prompt save failed")
                return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse({"ok": False, "error": f"unknown prompt {name!r}"}, status_code=404)


@app.get("/voice", response_class=HTMLResponse)
async def voice(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app.tts import engines as tts
    return _render(request, "voice", sel=tts.current_selection())


@app.post("/voice/select")
async def voice_select(engine: str = Form(...)) -> JSONResponse:
    try:
        from reachy_subconscious_expression_app.tts import engines as tts
        tts.set_selection(engine)
        log.info("voice engine set to %r", engine)
        return JSONResponse({"ok": True, "engine": engine})
    except Exception as e:
        log.exception("voice/select failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/voice/preview")
async def voice_preview(text: str = Form(...), engine: str = Form("")) -> JSONResponse:
    try:
        from reachy_subconscious_expression_app.tts import speak
        from reachy_subconscious_expression_app.tts import engines as tts
        chosen_engine = engine or None
        ok = speak(text, engine=chosen_engine)
        resolved_id, _ = tts.get_engine(chosen_engine)
        return JSONResponse({"ok": ok, "engine_id": resolved_id})
    except Exception as e:
        log.exception("voice/preview failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/personas", response_class=HTMLResponse)
async def personas(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app.personas import list_personas, default_persona
    return _render(
        request, "personas",
        personas=list_personas(),
        default_id=default_persona().id,
        tools_per_persona=src.tools_by_thread(),
    )


@app.get("/mcp_bridges", response_class=HTMLResponse)
async def mcp_bridges(request: Request) -> HTMLResponse:
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    return _render(
        request, "mcp_bridges",
        servers=reg.list_all(),
        aggregated_prompt=reg.aggregated_prompt_addendum(),
    )


@app.post("/mcp_bridges/toggle")
async def mcp_bridges_toggle(server_id: str = Form(...),
                             enabled: str = Form(...)) -> JSONResponse:
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    want = enabled.lower() in ("1", "true", "on", "yes")
    ok = reg.enable(server_id) if want else reg.disable(server_id)
    return JSONResponse({"ok": ok, "server_id": server_id, "enabled": want})


@app.post("/mcp_bridges/prompt_fragment")
async def mcp_bridges_prompt_fragment(server_id: str = Form(...),
                                       text: str = Form("")) -> JSONResponse:
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    ok = reg.set_prompt_fragment(server_id, text)
    return JSONResponse({"ok": ok, "server_id": server_id, "bytes": len(text)})


@app.post("/mcp_bridges/tool_filter")
async def mcp_bridges_tool_filter(
    server_id: str = Form(...),
    mode: str = Form("none"),
    tools: str = Form(""),
) -> JSONResponse:
    """M29.3 — set per-tool whitelist/blacklist. `tools` is comma-separated."""
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    names = [t.strip() for t in tools.split(",") if t.strip()]
    reg = MCPRegistry()
    ok = reg.set_tool_filter(server_id, mode, names)
    return JSONResponse({"ok": ok, "server_id": server_id, "mode": mode, "count": len(names)})


@app.post("/mcp_bridges/add_custom")
async def mcp_bridges_add_custom(
    server_id: str = Form(...),
    display_name: str = Form(""),
    description: str = Form(""),
    command: str = Form("uvx"),
    args: str = Form(""),
    env_json: str = Form("{}"),
    prompt_fragment: str = Form(""),
) -> JSONResponse:
    """M29.4 — register a user-supplied MCP server. `args` is comma-separated;
    `env_json` is a JSON object of `{"KEY": "value" or "${VAR}"}` pairs."""
    import json as _json
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry, MCPServerConfig
    try:
        env_dict = _json.loads(env_json) if env_json.strip() else {}
        if not isinstance(env_dict, dict):
            raise ValueError("env_json must decode to an object")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"env_json invalid: {e}"}, status_code=400)
    cfg = MCPServerConfig(
        id=server_id,
        display_name=display_name or server_id,
        description=description,
        command=command,
        args=[a.strip() for a in args.split(",") if a.strip()],
        env={str(k): str(v) for k, v in env_dict.items()},
        source="custom",
        prompt_fragment=prompt_fragment,
        default_prompt_fragment=description,
    )
    reg = MCPRegistry()
    ok = reg.add_custom(cfg)
    return JSONResponse({"ok": ok, "server_id": server_id})


@app.post("/mcp_bridges/remove")
async def mcp_bridges_remove(server_id: str = Form(...)) -> JSONResponse:
    """M29.4 — remove a custom server (preloaded servers cannot be removed)."""
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry
    reg = MCPRegistry()
    ok = reg.remove(server_id)
    return JSONResponse({"ok": ok, "server_id": server_id})


@app.post("/mcp_bridges/test")
async def mcp_bridges_test(server_id: str = Form(...)) -> JSONResponse:
    """M29.4 — bring a bridge up briefly, list its tools, tear it down.

    Returns {ok, tool_count, tool_names, error} so the UI can render
    a per-server "Test" verdict. Times out at 30 s.
    """
    import asyncio as _aio
    from contextlib import AsyncExitStack
    from reachy_subconscious_expression_app.llm_harness import (
        resolve_bridge_launch, _apply_tool_filter,
    )
    from reachy_subconscious_expression_app.mcp_registry import MCPRegistry

    reg = MCPRegistry()
    server = reg.get(server_id)
    if server is None:
        return JSONResponse({"ok": False, "error": f"unknown server {server_id!r}"}, status_code=404)
    try:
        cfg = resolve_bridge_launch(server_id, registry=reg)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"resolve failed: {e}"}, status_code=400)

    async def _probe():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import os as _os
        async with AsyncExitStack() as stack:
            params = StdioServerParameters(
                command=cfg.command, args=cfg.args,
                env={**_os.environ, **cfg.env},
            )
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listing = await session.list_tools()
            filtered = _apply_tool_filter(listing.tools, server)
            return {
                "ok": True,
                "tool_count_discovered": len(listing.tools),
                "tool_count_after_filter": len(filtered),
                "tool_names": [t.name for t in filtered],
            }

    try:
        result = await _aio.wait_for(_probe(), timeout=30.0)
    except _aio.TimeoutError:
        return JSONResponse({"ok": False, "error": "bridge probe timed out after 30s"}, status_code=504)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"bridge launch failed: {e}"}, status_code=502)
    return JSONResponse(result)


@app.get("/signals", response_class=HTMLResponse)
async def signals(request: Request) -> HTMLResponse:
    return _render(request, "signals", snap=src.signals_snapshot())


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "ts": time.time()}


# ---------- guardian sleep/wake (M8) -------------------------------------

@app.post("/sleep")
async def request_sleep(reason: str = Form("webui")) -> JSONResponse:
    """Signal guardian (if running in same process) OR write a marker file."""
    # If we're embedded into the same process as guardian, we'd call directly;
    # for M8 the WebUI is a sidecar so we drop a request file the guardian polls.
    try:
        path = Path("/tmp/reachy-guardian-request.txt")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"sleep\n{reason}\n{time.time()}\n")
        log.info("sleep request written (reason=%s)", reason)
        return JSONResponse({"ok": True, "action": "sleep", "reason": reason})
    except Exception as e:
        log.exception("sleep request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ---------- M20: notifications API ---------------------------------------

# Curated short aphorism library — every notification chains an aphorism in
# a contrasting voice (the "transition to another voice for some philosophical
# aphorism" feature). Voices are picked from PIPER_VOICES with a different
# choice from the notification voice.
_APHORISMS = [
    "What we know is a drop. What we don't know is an ocean.",
    "The unexamined life is not worth living.",
    "Time is the most precious thing a person can spend.",
    "The mind is not a vessel to be filled, but a fire to be kindled.",
    "Be the change you wish to see.",
    "Every act of attention is an act of love.",
    "Knowledge speaks. Wisdom listens.",
    "We are what we repeatedly do.",
    "He who has a why to live can bear almost any how.",
    "The only true wisdom is in knowing you know nothing.",
]


@app.post("/notify")
async def request_notify(
    title: str = Form(""),
    body: str = Form(...),
    urgency: str = Form("normal"),
    voice: str = Form(""),
) -> JSONResponse:
    """Post a notification. Subconscious plays announce + a paired aphorism."""
    import random
    import json as _json
    from pathlib import Path
    from reachy_subconscious_expression_app.queue import DesiresQueue
    from reachy_subconscious_expression_app.schema import MotionDesire
    from reachy_subconscious_expression_app.tts.engines import PIPER_VOICES

    primary_voice = (voice or "en_US-lessac-low").strip()
    # Pick a *different* voice for the aphorism.
    others = [v for v in PIPER_VOICES if v != primary_voice]
    aphorism_voice = random.choice(others) if others else primary_voice
    aphorism = random.choice(_APHORISMS)

    spoken = f"{title}. {body}" if title else body

    # Mix emotions + dances so notifications animate, not just sigh.
    notif_emotions = ["welcoming1", "enthusiastic1", "alert"] if urgency == "urgent" else \
                     ["welcoming1", "helpful1", "cheerful1"]
    notif_dances   = ["yeah_nod", "uh_huh_tilt", "headbanger_combo"] if urgency == "urgent" else \
                     ["simple_nod", "uh_huh_tilt", "side_glance_flick"]
    aph_emotions   = ["thoughtful1", "thoughtful2", "serenity1"]
    aph_dances     = ["pendulum_swing", "side_to_side_sway"]

    queue = DesiresQueue()
    notif_desire = MotionDesire(
        source="reaction", intent="alert" if urgency == "urgent" else "greet",
        primitives=[random.choice(notif_emotions + notif_dances)],
        intensity=0.7 if urgency == "urgent" else 0.5,
        announce_text=spoken,
        announce_engine="piper",
        announce_voice=primary_voice,
    )
    aph_desire = MotionDesire(
        source="ambient", intent="curious",
        primitives=[random.choice(aph_emotions + aph_dances)],
        intensity=0.4,
        announce_text=aphorism,
        announce_engine="piper",
        announce_voice=aphorism_voice,
    )
    queue.enqueue(notif_desire)
    queue.enqueue(aph_desire)

    # History log for the WebUI signals tab.
    history = Path("/tmp/reachy-notifications.jsonl")
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("a") as f:
        f.write(_json.dumps({
            "ts": time.time(),
            "title": title, "body": body, "urgency": urgency,
            "primary_voice": primary_voice,
            "aphorism": aphorism, "aphorism_voice": aphorism_voice,
            "desire_ids": [str(notif_desire.id), str(aph_desire.id)],
        }) + "\n")

    log.info("/notify queued urgency=%s primary=%r aphorism_voice=%r",
             urgency, primary_voice, aphorism_voice)
    return JSONResponse({
        "ok": True,
        "queued": 2,
        "primary_voice": primary_voice,
        "aphorism": aphorism,
        "aphorism_voice": aphorism_voice,
    })


@app.post("/wake")
async def request_wake(reason: str = Form("webui")) -> JSONResponse:
    try:
        path = Path("/tmp/reachy-guardian-request.txt")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"wake\n{reason}\n{time.time()}\n")
        log.info("wake request written (reason=%s)", reason)
        return JSONResponse({"ok": True, "action": "wake", "reason": reason})
    except Exception as e:
        log.exception("wake request failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ---------- websocket: live state feed ------------------------------------

@app.websocket("/ws/state")
async def ws_state(ws: WebSocket) -> None:
    """Push state snapshots at 1 Hz. M2 sends the announce-marker; later
    milestones will broadcast the real desires queue + state-machine
    transitions through this same channel."""
    await ws.accept()
    log.info("ws client connected")
    try:
        while True:
            await ws.send_json({
                "ts": time.time(),
                "signals": src.signals_snapshot(),
                "current_milestone": _milestone_payload(src.current_milestone()),
            })
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        log.info("ws client disconnected")


def _milestone_payload(m: src.Milestone | None) -> dict | None:
    if m is None:
        return None
    return {"id": m.id, "status": m.status, "title": m.title, "one_line": m.one_line}

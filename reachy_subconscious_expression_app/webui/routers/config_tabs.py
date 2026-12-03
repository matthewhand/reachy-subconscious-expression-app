"""HTML nav-tab pages + their config-write routes.

Routes (the management UI's tabs plus the POSTs they submit):
  overview, wake_words, backends (+ /backends/model, /test, /probe_all),
  tools, prompts (+ /prompts/save), voice (+ /voice/select, /voice/preview),
  personas (+ /personas/current GET/DELETE, /personas/select), signals,
  skills (+ /skills/{name}).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). Handler bodies are byte-identical; the shared primitives
they relied on as server module-globals (``_render``, ``_FAMILY``,
``_ADMIN``, ``_ERR_400``/``_ERR_404``, ``ErrorResponse``, ``src``, ``log``)
are captured from the live ``server`` module inside ``register(app)`` — see
``routers/mcp_bridges.py`` for the call-time-resolution rationale.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

# `Request` must be importable from THIS module's globals: FastAPI resolves a
# handler's `request: Request` annotation via the handler's __globals__ (this
# module), so it cannot be a register()-local. The rest of the shared
# primitives are only used in decorators (evaluated when register() runs) and
# handler bodies (resolved via the closure), so those stay register()-locals.
from fastapi import Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..redirects import redirect_preserving_query
from pydantic import BaseModel, ConfigDict


# M99 — a minimal valid 1x1 black JPEG used by the deep-pass endpoint TEST
# route to probe reachability WITHOUT a camera/real image. Hand-built so the
# test route never imports cv2 or touches the live camera contract.
import base64 as _b64
_TINY_JPEG = _b64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEB"
    "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQH/2wBDAQEBAQEBAQEBAQEBAQEB"
    "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQH/wAAR"
    "CAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAA"
    "AgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkK"
    "FhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWG"
    "h4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl"
    "5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREA"
    "AgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYk"
    "NOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOE"
    "hYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk"
    "5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD+/iiiigD/2Q=="
)


def _write_activity_marker(message: str) -> None:
    """Write activity marker so it shows in top navbar via WS (same as control routes)."""
    try:
        from ...core.announce_marker import write_announce_marker
        write_announce_marker(message)
    except Exception:
        pass



class _WakeArmedBody(BaseModel):
    """POST /wake_words/armed body (M67). ``default``, ``library`` and ``thresholds``
    optional. ``thresholds`` is {model: float} — higher value = stricter detection
    (less sensitive). Defaults to 0.98 per model when omitted."""
    model_config = ConfigDict(extra="forbid")
    armed: list[str]
    default: str | None = None
    library: str | None = None
    thresholds: dict[str, float] | None = None


class _WakeModeBody(BaseModel):
    """POST /wake_words/mode body (M64) — re-point ONE wake-word's mode."""
    model_config = ConfigDict(extra="forbid", protected_namespaces=())
    model: str
    mode: str


class NetworkTTSConfig(BaseModel):
    """M93 — JSON body for /voice/network/save.

    JSON (not Form) per the M49.9 middleware policy: new mutating endpoints
    must take application/json so cross-origin form posts get preflighted;
    the _FORM_EXEMPT_PATHS list shrinks rather than grows."""
    # `model` is the OpenAI-compat field name; silence pydantic's protected-
    # namespace warning rather than renaming the wire format.
    model_config = ConfigDict(protected_namespaces=())

    url: str = ""
    model: str = ""
    voice: str = ""
    instructions: str = ""
    key: str = ""           # empty = keep the stored secret
    clear_key: bool = False


class NetworkTTSTestRequest(BaseModel):
    """M93 — JSON body for /voice/network/test."""
    text: str = "Network voice check: one, two, three."


class VisionLLMConfig(BaseModel):
    """M99 — JSON body for /settings/vision_llm/save (guard vision deep-pass).

    JSON (not Form) per the M49.9 middleware policy. ``model`` is the
    OpenAI-compat field name; silence pydantic's protected-namespace warning."""
    model_config = ConfigDict(protected_namespaces=())

    url: str = ""
    model: str = ""
    key: str = ""            # empty = keep the stored secret
    clear_key: bool = False
    enabled: bool = False    # master enable/allow-cloud toggle


class VisionLLMTestRequest(BaseModel):
    """M99 — JSON body for /settings/vision_llm/test (no fields needed)."""
    model_config = ConfigDict(extra="ignore")


class VoiceDepAction(BaseModel):
    """JSON body for /voice/deps/install and /voice/deps/uninstall.

    JSON (not Form) per M49.9: package install/uninstall mutates the venv
    and must not be form-postable from an untrusted origin without preflight.
    """
    model_config = ConfigDict(extra="forbid")
    engine: str
    # Uninstall only: wipe HF/supertonic model caches too (default True).
    clear_models: bool = True


def register(app) -> None:
    from .. import server as S

    log = S.log
    _render = S._render
    _FAMILY = S._FAMILY
    _ADMIN = S._ADMIN
    _ERR_400 = S._ERR_400
    _ERR_404 = S._ERR_404
    ErrorResponse = S.ErrorResponse
    src = S.src

    @app.get("/overview", tags=["webui"], dependencies=_FAMILY)
    async def overview(request: Request):
        """Legacy Overview tab → Operating Mode (overview is global chrome)."""
        return redirect_preserving_query(request, "/glance")

    def _wake_armed_payload() -> dict:
        """Effective armed-set view shared by the tab render + the JSON GET.

        ``armed``/``default`` come from the FULL precedence chain
        (file > user setting > REACHY_WAKE_WORDS / REACHY_WAKE_MODELS
        > DEFAULT_WAKE_MODELS) via ``resolve_wake_models``; ``source``
        says which layer won so the UI can explain itself.
        """
        import os as _os
        from reachy_subconscious_expression_app.guardian.orchestrator import (
            resolve_wake_models,
        )
        from reachy_subconscious_expression_app.wakewords import armed_set
        from reachy_subconscious_expression_app.wakewords.registry import (
            STOP_WORD_NAME, list_models,
        )
        from reachy_subconscious_expression_app.wakewords import mode_map
        resolved = resolve_wake_models()
        default = armed_set.effective_default(resolved)
        if armed_set.armed_override() is not None:
            source = "file"
        else:
            from reachy_subconscious_expression_app.core import user_settings as _us
            if (_us.get("wake_words") or "").strip():
                source = "user"
            elif ((_os.environ.get("REACHY_WAKE_WORDS")
                   or _os.environ.get("REACHY_WAKE_MODELS") or "").strip()):
                source = "env"
            else:
                source = "defaults"
        lib = armed_set.effective_library()
        lib_source = "file" if armed_set.library_override() is not None else "default"
        names = sorted(list_models(library=lib).keys())
        # What saying each word *does* (action words + chat/ha_assist routing).
        # Presentation via capabilities.wake_mode_for — same seam as the Wake
        # Words settings table. Action words (help / guard) are NOT in modes.
        from reachy_subconscious_expression_app.core.capabilities import (
            GUARD_WAKE_MODEL,
            HELP_WAKE_MODEL,
            wake_mode_for,
        )
        routes: dict[str, dict] = {}
        for n in names:
            label = wake_mode_for(n)
            if n == HELP_WAKE_MODEL:
                kind, short = "help", "Help / announce"
            elif GUARD_WAKE_MODEL and n == GUARD_WAKE_MODEL:
                kind, short = "guard", "Guard toggle"
            elif n == STOP_WORD_NAME:
                kind, short = "stop", "Stop word"
            elif "ha_assist" in label.lower() or "falls back" in label.lower():
                kind, short = "ha_assist", "HA assist → chat"
            elif label.startswith("chat"):
                kind, short = "chat", label  # "chat — Persona"
            else:
                kind, short = "other", label or "unassigned"
            routes[n] = {"kind": kind, "label": label, "short": short}
        return {
            "armed": resolved,
            "default": default,
            "library": lib,
            "library_source": lib_source,
            "source": source,
            "available": names,
            "broken": dict(armed_set.BROKEN_MODELS),
            "stop_word": STOP_WORD_NAME,
            # M64 — routed mode per ROUTABLE model (file > defaults). Action
            # words + the stop word are absent by design: they dispatch
            # before mode resolution and cannot be re-pointed.
            "modes": mode_map.effective_modes(),
            "mode_options": list(mode_map.MODES),
            # Full operator-facing "what does this word do?" map (includes
            # action words). Sleep pad + any consumer of /wake_words/armed.
            "routes": routes,
            # Known action bindings so UIs can highlight them without hardcoding.
            "action_words": {
                "help": HELP_WAKE_MODEL,
                "guard": GUARD_WAKE_MODEL,
            },
            "thresholds": {},
        }

    @app.get("/wake_words", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def wake_words(request: Request) -> HTMLResponse:
        """M67 — interactive Wake Words tab: per-model arm toggles, default
        picker, broken-model badges, armed count. Saves apply live (~1-3 s,
        no restart) via the guardian's armed-set file poll."""
        from reachy_subconscious_expression_app.identity.personas import (
            persona_for_wake,
        )
        from reachy_subconscious_expression_app.wakewords import armed_set
        payload = _wake_armed_payload()
        words = src.wake_words(armed_names=set(payload["armed"]),
                               default_name=payload["default"],
                               library=payload["library"])
        # Map each wake-word id → its summoned persona (None if unmapped) so
        # the tab can show who answers each word, next to where they're armed.
        wake_to_persona = {w.name: persona_for_wake(w.name) for w in words}
        return _render(
            request, "wake_words",
            words=words,
            wake_to_persona=wake_to_persona,
            # Seeded into the Alpine x-data attribute as single-quoted JS
            # strings (model names are [a-z_]) — double-quoted JSON would
            # terminate the double-quoted HTML attribute.
            armed_seed=payload["armed"],
            default_name=payload["default"],
            armed_source=payload["source"],
            modes=payload["modes"],
            current_library=payload["library"],
            library_source=payload.get("library_source", "default"),
            supported_libraries=armed_set.SUPPORTED_LIBRARIES,
        )

    @app.get("/wake_words/armed", tags=["control"], dependencies=_FAMILY)
    async def get_wake_armed() -> dict:
        """M67 — the effective armed-set (resolved through the file > env >
        defaults precedence chain) + which layer won + the broken map +
        current library preference."""
        return _wake_armed_payload()

    @app.post("/wake_words/armed", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_wake_armed(body: _WakeArmedBody) -> JSONResponse:
        """M67 — persist the armed-set (+ default) to the file-backed store
        (FAMILY). 400 on: empty set (at least one model must stay armed),
        unknown names, the stop-word, the known-broken ``hey_monster``, or a
        default outside the armed set. The RUNNING guardian polls the file
        once a second and re-arms the listener in-place — applied in
        typically <2 s (worst ~3 s), no service restart."""
        from reachy_subconscious_expression_app.wakewords import armed_set

        try:
            # Persist armed/default/library only. Thresholds are accepted on the
            # body for older clients but are NOT stored or applied until
            # armed_set + listener support them — never pretend they were.
            armed_set.set_armed(
                body.armed, default=body.default, library=body.library,
            )
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)},
                                status_code=400)
        out = {"ok": True, **_wake_armed_payload()}
        if body.thresholds is not None:
            out["thresholds_ignored"] = True
            out["thresholds_note"] = (
                "per-model thresholds are not stored yet; listening set saved only"
            )
        return JSONResponse(out)

    @app.post("/wake_words/mode", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def set_wake_mode(body: _WakeModeBody) -> JSONResponse:
        """M64 — re-point one wake-word's MODE in the file-backed map
        (FAMILY). 400 on: unknown mode, unknown model, the stop-word, or an
        action wake-word (help/guard — they dispatch before mode resolution).
        No restart and no listener re-arm needed: the guardian consults the
        map per wake EVENT, so the change applies on the very next wake.
        ``ha_assist`` is selectable but STUBBED until M65 — the guardian
        WARNs + falls back to expressive_chat."""
        from reachy_subconscious_expression_app.wakewords import mode_map

        try:
            mode_map.set_mode(body.model, body.mode)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)},
                                status_code=400)
        return JSONResponse({"ok": True, **_wake_armed_payload()})

    @app.get("/behaviours", tags=["webui"], dependencies=_FAMILY)
    async def behaviours(request: Request) -> RedirectResponse:
        # The Behaviours tab folded into the Settings page (its registry cards
        # + quiet-mode panel render there now). Kept as a redirect so old
        # bookmarks and in-app links keep working.
        return redirect_preserving_query(request, "/settings")

    @app.get("/guard", tags=["webui"], dependencies=_FAMILY)
    async def guard(request: Request):
        """Legacy Guard tab URL → Operating Mode Guard panel."""
        return redirect_preserving_query(request, "/glance?mode=guard")

    @app.get("/backends", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def backends(request: Request) -> HTMLResponse:
        from reachy_subconscious_expression_app.llm import llm_models
        return _render(
            request, "backends",
            backends=src.backends(),
            curated_models=llm_models.list_curated_with_measurements(),
            current_model=llm_models.read_current_model(),
        )

    @app.post("/backends/model", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def backends_set_model(model_id: str = Form(...)) -> JSONResponse:
        """M31 — persist the active LLM model id (curated or freeform)."""
        from reachy_subconscious_expression_app.llm import llm_models
        model_id = model_id.strip()
        if not model_id:
            return JSONResponse({"ok": False, "error": "model_id is required"}, status_code=400)
        llm_models.write_current_model(model_id)
        return JSONResponse({"ok": True, "model_id": model_id, "curated": llm_models.is_curated(model_id)})

    @app.post("/backends/model/test", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400,
                         502: {"model": ErrorResponse, "description": "Upstream LLM call failed."},
                         504: {"model": ErrorResponse, "description": "Upstream LLM probe timed out."}})
    async def backends_test_model(
        model_id: str = Form(...),
        with_tool: str = Form("true"),
    ) -> JSONResponse:
        """M31 — live probe a model: roundtrip + (optional) tool-call check.

        Reads the HF token from `~/.cache/huggingface/token` (file produced by
        `huggingface-cli login`). 30 s timeout.
        """
        import asyncio as _aio
        import time as _time
        from openai import AsyncOpenAI
        from reachy_subconscious_expression_app.llm import llm_models

        token = llm_models.hf_token()
        if not token:
            return JSONResponse(
                {"ok": False,
                 "error": "no HF token in env or ~/.cache/huggingface/token",
                 "hint": "Run `huggingface-cli login` or set HF_TOKEN env var."},
                status_code=400,
            )
        want_tool = with_tool.lower() in ("1", "true", "yes", "on")

        tools = [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get current weather for a city. Returns Celsius.",
                "parameters": {"type": "object",
                               "properties": {"city": {"type": "string"}},
                               "required": ["city"]},
            }
        }] if want_tool else None

        client = AsyncOpenAI(
            api_key=token,
            base_url=llm_models.hf_router_base_url(),
            timeout=30,
        )

        async def _probe():
            t0 = _time.time()
            msgs = (
                [{"role": "user", "content": "What's the weather in Paris? Use the tool."}]
                if want_tool else
                [{"role": "user", "content": "Say the literal word OK and nothing else."}]
            )
            kwargs = dict(model=model_id, messages=msgs, max_tokens=200)
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
            r = await client.chat.completions.create(**kwargs)
            dt_ms = int((_time.time() - t0) * 1000)
            msg = r.choices[0].message
            tcs = msg.tool_calls or []
            return {
                "ok": True,
                "model_id": model_id,
                "latency_ms": dt_ms,
                "tool_called": bool(tcs),
                "tool_name": tcs[0].function.name if tcs else None,
                "tool_args": tcs[0].function.arguments if tcs else None,
                "reply_text": msg.content,
                "wanted_tool": want_tool,
            }

        try:
            result = await _aio.wait_for(_probe(), timeout=35.0)
        except _aio.TimeoutError:
            return JSONResponse({"ok": False, "error": "probe timed out after 35s"}, status_code=504)
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=502)
        # Record the measured latency so the UI tier display can self-update.
        from reachy_subconscious_expression_app.llm import llm_models as _lm
        if _lm.is_curated(model_id):
            result["measured_tier"] = _lm.write_measured_latency(model_id, result["latency_ms"])
        return JSONResponse(result)

    @app.post("/backends/model/probe_all", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def backends_probe_all() -> JSONResponse:
        """M31 v2 — probe every curated model in parallel; persist latencies.

        Returns {results: [{model_id, latency_ms, tier, ok, tool_called, error}]}.
        Up to 60 s total (concurrent probes; each individually capped at 35 s).
        """
        import asyncio as _aio
        import time as _time
        from openai import AsyncOpenAI
        from reachy_subconscious_expression_app.llm import llm_models as _lm

        token = _lm.hf_token()
        if not token:
            return JSONResponse(
                {"ok": False,
                 "error": "no HF token in env or ~/.cache/huggingface/token",
                 "hint": "Run `huggingface-cli login` or set HF_TOKEN env var."},
                status_code=400,
            )
        client = AsyncOpenAI(api_key=token, base_url=_lm.hf_router_base_url(), timeout=35)
        tools = [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get current weather for a city.",
                "parameters": {"type": "object",
                               "properties": {"city": {"type": "string"}},
                               "required": ["city"]},
            }
        }]

        async def _one(model_id: str) -> dict:
            t0 = _time.time()
            try:
                r = await _aio.wait_for(
                    client.chat.completions.create(
                        model=model_id,
                        messages=[{"role": "user",
                                   "content": "What's the weather in Paris? Use the tool."}],
                        tools=tools, tool_choice="auto", max_tokens=200,
                    ),
                    timeout=35.0,
                )
                dt = int((_time.time() - t0) * 1000)
                tcs = r.choices[0].message.tool_calls or []
                tier = _lm.write_measured_latency(model_id, dt)
                return {"model_id": model_id, "ok": True, "latency_ms": dt,
                        "tier": tier, "tool_called": bool(tcs)}
            except Exception as e:
                return {"model_id": model_id, "ok": False,
                        "error": f"{type(e).__name__}: {str(e)[:120]}"}

        coros = [_one(m.id) for m in _lm.CURATED_MODELS]
        results = await _aio.gather(*coros, return_exceptions=False)
        return JSONResponse({"ok": True, "results": results})

    @app.get("/tools", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def tools(request: Request) -> HTMLResponse:
        return _render(request, "tools", tools=src.tools_by_thread())

    @app.get("/prompts", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def prompts(request: Request) -> HTMLResponse:
        return _render(request, "prompts", prompts=src.prompts())

    # UX pass 2 — backing route for the Prompts tab's "Reset to default"
    # button. Returns the pristine stock text (the read-only ``.stock.txt``
    # package-data snapshot — /prompts/save overwrites the live file in
    # place, so the snapshot is the only on-disk pristine copy) alongside
    # the current text. Read-only; FAMILY like the page itself. The button
    # only FILLS the textarea — persisting still requires an explicit Save.
    @app.get("/prompts/default", tags=["webui"], dependencies=_FAMILY,
             responses={404: _ERR_404})
    async def prompt_default(name: str) -> JSONResponse:
        """UX pass 2 — pristine stock text for one prompt (+ current text)."""
        for p in src.prompts():
            if p.name == name:
                return JSONResponse({"ok": True, "name": p.name,
                                     "default": p.default_text,
                                     "current": p.text})
        return JSONResponse({"ok": False,
                             "error": f"unknown prompt {name!r}"},
                            status_code=404)

    # /prompts/save is FAMILY per critic 4's sensitivity matrix (operator
    # prompt edits are not a critical action; prompt text is consumed by the
    # LLM, not executable config). Tagged `admin` in OpenAPI for grouping but
    # the actual sensitivity is family.
    @app.post("/prompts/save", tags=["admin"], dependencies=_FAMILY,
              responses={404: _ERR_404,
                         500: {"model": ErrorResponse, "description": "Disk write failure."}})
    async def save_prompt(name: str = Form(...), text: str = Form(...)) -> JSONResponse:
        """Persist a prompt edit. `name` is one of the Prompt.name values."""
        for p in src.prompts():
            if p.name == name:
                try:
                    p.path.parent.mkdir(parents=True, exist_ok=True)
                    _tmp = p.path.with_suffix(p.path.suffix + ".tmp")
                    with open(_tmp, "w", encoding="utf-8") as _f:
                        _f.write(text)
                        _f.flush()
                        os.fsync(_f.fileno())
                    _tmp.replace(p.path)
                    log.info("prompt %r saved (%d bytes)", name, len(text))
                    return JSONResponse({"ok": True, "bytes": len(text)})
                except Exception as e:
                    log.exception("prompt save failed")
                    return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
        return JSONResponse({"ok": False, "error": f"unknown prompt {name!r}"}, status_code=404)

    @app.get("/animation_audio", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def animation_audio_page(request: Request) -> HTMLResponse:
        """Settings → Animation audio: per-primitive sound toggles + pick filter."""
        return _render(request, "animation_audio")

    @app.get("/voice", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def voice(request: Request) -> HTMLResponse:
        # M93: `network` carries the effective REACHY_TTS_NETWORK_* values so
        # the panel pre-populates. network_status() NEVER includes the key
        # value — only set/length/last-4 — so this FAMILY-tier GET cannot
        # leak the secret (writes stay ADMIN below, matching /credentials/set).
        from reachy_subconscious_expression_app.core.credentials import DEFAULT_ENV_FILE
        from reachy_subconscious_expression_app.tts import engines as tts
        from reachy_subconscious_expression_app.tts import packages as tts_pkgs
        from reachy_subconscious_expression_app.tts.voice_matrix import build_voice_matrix
        return _render(request, "voice", sel=tts.current_selection(),
                       network=tts.network_status(),
                       env_path=str(DEFAULT_ENV_FILE),
                       optional_engines=[s.as_dict() for s in tts_pkgs.status_all()],
                       voice_matrix=build_voice_matrix())

    @app.get("/voice/matrix", tags=["webui"], dependencies=_FAMILY)
    async def voice_matrix_api() -> JSONResponse:
        """Read-only chat vs announcement voice matrix (Voice Unification Phase 1).

        API-only; not consumed by the tab.
        """
        from reachy_subconscious_expression_app.tts.voice_matrix import build_voice_matrix
        return JSONResponse({"ok": True, **build_voice_matrix()})

    @app.get("/voice/deps", tags=["webui"], dependencies=_FAMILY)
    async def voice_deps_status() -> JSONResponse:
        """Disk + install status for optional on-device TTS engines (piper/supertonic)."""
        from reachy_subconscious_expression_app.tts import packages as tts_pkgs
        return JSONResponse({
            "ok": True,
            "engines": [s.as_dict() for s in tts_pkgs.status_all()],
        })

    @app.post("/voice/deps/install", tags=["admin"], dependencies=_ADMIN,
              responses={202: {"description": "Job accepted"}, 400: _ERR_400,
                         500: {"model": ErrorResponse}})
    async def voice_deps_install(body: VoiceDepAction) -> JSONResponse:
        """Queue an optional on-device TTS engine install; return 202 + job id.

        The pip work runs in a background thread; poll
        ``GET /voice/deps/jobs/{job_id}`` for progress (#315).
        """
        from reachy_subconscious_expression_app.tts import packages as tts_pkgs
        from reachy_subconscious_expression_app.webui import voice_deps_jobs as jobs

        engine = body.engine.strip().lower()
        job = jobs.new_job("install", engine)

        def _run() -> dict:
            return tts_pkgs.install(engine)

        threading.Thread(target=jobs.run_job, args=(job.id, _run), daemon=True).start()
        return JSONResponse({"ok": True, "job_id": job.id, "state": job.state},
                            status_code=202)

    @app.post("/voice/deps/uninstall", tags=["admin"], dependencies=_ADMIN,
              responses={202: {"description": "Job accepted"}, 400: _ERR_400,
                         500: {"model": ErrorResponse}})
    async def voice_deps_uninstall(body: VoiceDepAction) -> JSONResponse:
        """Queue an optional on-device TTS engine uninstall; return 202 + job id.

        The pip work runs in a background thread; poll
        ``GET /voice/deps/jobs/{job_id}`` for progress (#315).
        """
        from reachy_subconscious_expression_app.tts import packages as tts_pkgs
        from reachy_subconscious_expression_app.webui import voice_deps_jobs as jobs

        engine = body.engine.strip().lower()
        clear = bool(body.clear_models)
        job = jobs.new_job("uninstall", engine)

        def _run() -> dict:
            return tts_pkgs.uninstall(engine, clear_models=clear)

        threading.Thread(target=jobs.run_job, args=(job.id, _run), daemon=True).start()
        return JSONResponse({"ok": True, "job_id": job.id, "state": job.state},
                            status_code=202)

    @app.get("/voice/deps/jobs/{job_id}", tags=["webui"], dependencies=_FAMILY)
    async def voice_deps_job_status(job_id: str) -> JSONResponse:
        """Progress for a voice-deps install/uninstall job (#315)."""
        from reachy_subconscious_expression_app.webui import voice_deps_jobs as jobs

        job = jobs.get_job(job_id)
        if job is None:
            return JSONResponse({"ok": False, "error": "unknown job"}, status_code=404)
        return JSONResponse({"ok": True, **job.as_dict()})

    @app.post("/voice/select", tags=["expression"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse, "description": "Engine selection failed."}})
    async def voice_select(engine: str = Form(...)) -> JSONResponse:
        try:
            from reachy_subconscious_expression_app.tts import engines as tts
            tts.set_selection(engine)
            log.info("voice engine set to %r", engine)
            return JSONResponse({"ok": True, "engine": engine})
        except Exception as e:
            log.exception("voice/select failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/voice/preview", tags=["expression"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse, "description": "TTS preview failed."}})
    async def voice_preview(
        text: str = Form(...),
        engine: str = Form(""),
        arm: str = Form(""),
    ) -> JSONResponse:
        """Speak ``text`` via announcement TTS.

        Optional form field ``arm=1`` turns the announce gate on first (Puppet
        Speak tools pad — one click should talk even when gate defaults OFF).
        """
        try:
            from reachy_subconscious_expression_app.tts import speak
            from reachy_subconscious_expression_app.tts import engines as tts
            from reachy_subconscious_expression_app.tts import gate as tts_gate
            armed = False
            want_arm = str(arm or "").strip().lower() in ("1", "true", "yes", "on")
            # Mute-all latch (SFX vol 0%) silences the room — refuse with honesty
            # so Voice Speak cannot report ok while speakers are latched silent.
            try:
                from reachy_subconscious_expression_app.expression import animation_audio as aa
                if (not aa.sound_enabled()) and aa.pre_silent_volume() is not None:
                    return JSONResponse({
                        "ok": False,
                        "error": "Speakers muted (vol 0%)",
                        "hint": "Turn top-bar SFX on (Mute all latched silence)",
                        "engine_id": None,
                        "speakers_muted": True,
                        "announce_armed": False,
                    })
            except Exception:
                pass
            if not tts_gate.enabled():
                if want_arm:
                    tts_gate.set_enabled(True)
                    armed = True
                else:
                    return JSONResponse({
                        "ok": False,
                        "error": "Announcement TTS is off",
                        "hint": "Turn top-bar Announce on, or Speak with arm=1",
                        "engine_id": None,
                    })
            chosen_engine = engine or None
            ok = speak(text, engine=chosen_engine)
            resolved_id, _ = tts.get_engine(chosen_engine)
            if not ok:
                return JSONResponse({
                    "ok": False,
                    "error": "TTS engine produced no audio",
                    "hint": "Check Settings → Voice engine / network TTS",
                    "engine_id": resolved_id,
                    "announce_armed": armed,
                })
            return JSONResponse({
                "ok": True,
                "engine_id": resolved_id,
                "announce_armed": armed,
            })
        except Exception as e:
            log.exception("voice/preview failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    # M93 — structured network-TTS (M28) config panel on the Voice tab.
    #
    # Tier rationale: the save route writes REACHY_TTS_NETWORK_KEY into
    # ~/reachy-boot/.env — the established tier for secret-writing is ADMIN
    # (/credentials/set), so this matches it. The test-speak route only
    # exercises the already-configured engine (no secret in, no secret out)
    # and matches /voice/preview at FAMILY.
    @app.post("/voice/network/save", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def voice_network_save(cfg: NetworkTTSConfig) -> JSONResponse:
        """Persist the REACHY_TTS_NETWORK_* family to the .env file.

        Semantics:
          - url/model/voice/instructions are written as submitted (stripped);
            an emptied field writes `KEY=` — an explicit live clear that
            shadows any stale unit-start process-env snapshot (see
            tts.engines.resolve_network_env precedence).
          - `key` empty means KEEP the stored secret (standard password-field
            contract); non-empty overwrites it. `clear_key=1` clears it.
          - Applies WITHOUT restart: the engine re-reads the .env at
            speak-time, so the very next utterance uses the new values.
        """
        from reachy_subconscious_expression_app.core.credentials import write_env_file
        from reachy_subconscious_expression_app.tts import engines as tts
        updates = {
            tts.NETWORK_URL_ENV: cfg.url.strip(),
            tts.NETWORK_MODEL_ENV: cfg.model.strip(),
            tts.NETWORK_VOICE_ENV: cfg.voice.strip(),
            tts.NETWORK_INSTRUCTIONS_ENV: cfg.instructions.strip(),
        }
        if cfg.clear_key:
            updates[tts.NETWORK_KEY_ENV] = ""
        elif cfg.key.strip():
            updates[tts.NETWORK_KEY_ENV] = cfg.key.strip()
        try:
            changed = write_env_file(updates)
        except ValueError as e:
            return JSONResponse(
                {"ok": False, "error": str(e),
                 "hint": "Values must be single-line (no newlines)."},
                status_code=400)
        status = tts.network_status()
        log.info("voice/network/save: %d keys changed, available=%s",
                 changed, status["available"])
        return JSONResponse({"ok": True, "changed": changed,
                             "available": status["available"],
                             "key_set": status["key_set"],
                             "key_last4": status["key_last4"]})

    @app.post("/voice/network/test", tags=["expression"], dependencies=_FAMILY,
              responses={400: _ERR_400,
                         502: {"model": ErrorResponse,
                               "description": "Network TTS synthesis failed."}})
    async def voice_network_test(
        req: NetworkTTSTestRequest | None = None,
    ) -> JSONResponse:
        """Test-speak through the network engine ONLY — no espeak fallback.

        /voice/preview falls back to espeak on engine failure, which would
        mask a misconfigured URL/key with a working on-device voice. A config
        test must be truthful, so we drive the engine + sink directly.

        Honours the WIP master TTS gate (default OFF) so a test cannot bypass
        the deliberate silence until announcement TTS is re-enabled.
        """
        from reachy_subconscious_expression_app.tts import engines as tts
        from reachy_subconscious_expression_app.tts import gate as tts_gate
        from reachy_subconscious_expression_app.tts.audio_sink import get_sink
        if not tts_gate.enabled():
            return JSONResponse(
                {"ok": False, "error": "announcement TTS is off (WIP)",
                 "hint": "Enable Settings → Announcement TTS (WIP) first."},
                status_code=400)
        text = (req or NetworkTTSTestRequest()).text
        eng = tts.ENGINES.get("network")
        if eng is None or not eng.is_available():
            return JSONResponse(
                {"ok": False, "error": "network TTS not configured",
                 "hint": "Set URL and KEY in the panel above, then save."},
                status_code=400)
        wav = await asyncio.to_thread(eng.synthesize_to_wav, text)
        if wav is None:
            return JSONResponse(
                {"ok": False, "error": "network synthesis failed",
                 "hint": "Check the URL, key, and model name; see the tts log "
                         "for the upstream error."},
                status_code=502)
        def _play() -> bool:
            return bool(get_sink().play_blocking(wav))
        ok = await asyncio.to_thread(_play)
        return JSONResponse({"ok": bool(ok), "engine_id": "network"})

    # M99 — guard vision DEEP-PASS config (user-provided LLM-vision endpoint).
    #
    # Tier rationale (mirrors the M93 network-TTS panel): the save route writes
    # VISION_LLM_KEY into ~/reachy-boot/.env — the established tier for secret
    # writes is ADMIN (/credentials/set), so this matches it. The test route
    # only exercises the already-configured endpoint (no secret in, no secret
    # out) and sits at FAMILY like /voice/network/test.
    @app.post("/settings/vision_llm/save", tags=["admin"], dependencies=_ADMIN,
              responses={400: _ERR_400})
    async def vision_llm_save(cfg: VisionLLMConfig) -> JSONResponse:
        """Persist the VISION_LLM_* family to the .env file (guard deep-pass).

        Semantics (mirror /voice/network/save):
          - url/model are written as submitted (stripped); an emptied field
            writes `KEY=` (an explicit live clear that shadows the stale
            unit-start process-env snapshot — see vision_llm.resolve_env).
          - `key` empty KEEPS the stored secret; non-empty overwrites it;
            `clear_key=1` clears it. A key is OPTIONAL (LAN Ollama needs none).
          - `enabled` is the master allow-cloud toggle written as on/off.
          - Applies WITHOUT restart: the client re-reads the .env on the next
            deep pass.
        """
        from reachy_subconscious_expression_app.core.credentials import write_env_file
        from reachy_subconscious_expression_app.guard import vision_llm as vl
        updates = {
            vl.VISION_LLM_URL_ENV: cfg.url.strip(),
            vl.VISION_LLM_MODEL_ENV: cfg.model.strip(),
            vl.VISION_LLM_ENABLED_ENV: "on" if cfg.enabled else "off",
        }
        if cfg.clear_key:
            updates[vl.VISION_LLM_KEY_ENV] = ""
        elif cfg.key.strip():
            updates[vl.VISION_LLM_KEY_ENV] = cfg.key.strip()
        try:
            changed = write_env_file(updates)
        except ValueError as e:
            return JSONResponse(
                {"ok": False, "error": str(e),
                 "hint": "Values must be single-line (no newlines)."},
                status_code=400)
        status = vl.VisionLLMClient().status()
        log.info("vision_llm/save: %d keys changed, configured=%s enabled=%s",
                 changed, status["configured"], status["enabled"])
        return JSONResponse({"ok": True, "changed": changed,
                             "configured": status["configured"],
                             "enabled": status["enabled"],
                             "key_set": status["key_set"],
                             "key_last4": status["key_last4"]})

    @app.post("/settings/vision_llm/test", tags=["webui"], dependencies=_FAMILY,
              responses={400: _ERR_400,
                         502: {"model": ErrorResponse,
                               "description": "Deep-pass endpoint call failed."}})
    async def vision_llm_test(
        req: VisionLLMTestRequest | None = None,
    ) -> JSONResponse:
        """Probe the configured deep-pass endpoint with a tiny synthetic frame.

        Sends a 1x1 JPEG (NO camera, NO real image) so the operator can confirm
        URL/model/key reachability without engaging guard mode. 400 if the
        endpoint isn't configured/enabled; 502 if the call returns no verdict
        (unreachable / auth / bad model / unparseable). On success reports the
        labels the endpoint returned (often empty for a 1x1 frame — that's fine;
        a parseable verdict means the round-trip works)."""
        from reachy_subconscious_expression_app.guard.vision_llm import VisionLLMClient
        client = VisionLLMClient()
        if not client.is_configured():
            return JSONResponse(
                {"ok": False, "error": "deep-pass endpoint not configured",
                 "hint": "Set URL + model and tick Enable, then save."},
                status_code=400)
        verdict = client.verify(_TINY_JPEG)
        if verdict is None:
            return JSONResponse(
                {"ok": False, "error": "deep-pass endpoint call failed",
                 "hint": "Check the URL, model name, and key; see the "
                         "guard.vision_llm log for the upstream error."},
                status_code=502)
        return JSONResponse({"ok": True, "labels": list(verdict.labels),
                             "description": verdict.description})

    @app.get("/personas", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def personas(request: Request) -> HTMLResponse:
        from reachy_subconscious_expression_app.identity.personas import (
            list_personas, featured_personas, archived_personas,
            default_persona, current_persona, personas_config_file,
        )
        pcfg = personas_config_file()
        show_archived = bool(request.query_params.get("debug"))
        for_active = (request.query_params.get("for") == "active")
        return _render(
            request, "personas",
            personas=list_personas(),
            featured=featured_personas(),
            archived=archived_personas(),
            default_id=default_persona().id if default_persona() else "",
            current_id=current_persona().id,
            # Separate active-mode persona store was scope-reverted; no second highlight.
            active_id=None,
            for_active=for_active,
            tools_per_persona=src.tools_by_thread(),
            personas_path=str(pcfg) if pcfg else None,
            debug=show_archived,
        )

    @app.get("/personas/current", tags=["expression"], dependencies=_FAMILY)
    async def personas_current() -> JSONResponse:
        """Read the currently-selected persona (file-backed, persists across restarts).

        Returns the full persona record so callers don't need a second lookup."""
        from reachy_subconscious_expression_app.identity.personas import current_persona, current_persona_file
        p = current_persona()
        pf = current_persona_file()
        return JSONResponse({
            "id": p.id, "name": p.name, "voice": p.voice,
            "attitude": p.attitude, "wake_emotion": p.wake_emotion,
            "description": p.description,
            "source_file": str(pf),
            "is_default": not pf.exists(),
        })

    @app.get("/personas/list", tags=["webui"], dependencies=_FAMILY)
    async def personas_list() -> JSONResponse:
        """Lightweight list of all personas (for glance custom view etc)."""
        from reachy_subconscious_expression_app.identity.personas import list_personas
        ps = list_personas()
        return JSONResponse({
            "personas": [
                {
                    "id": p.id,
                    "name": p.name,
                    "description": p.description,
                    "wake_emotion": p.wake_emotion,
                }
                for p in ps
            ]
        })

    @app.post("/personas/select", tags=["expression"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def personas_select(name: str = Form(...)) -> JSONResponse:
        """Set the live persona by display name or wake-id. Persists to disk so
        the next conv session + the subconscious thread pick it up on restart.
        Returns 400 on unknown name."""
        from reachy_subconscious_expression_app.identity.personas import set_current_persona
        try:
            p = set_current_persona(name)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        _write_activity_marker(f"UI: selected persona {p.name}")
        return JSONResponse({"ok": True, "id": p.id, "name": p.name})

    @app.delete("/personas/current", tags=["expression"], dependencies=_FAMILY)
    async def personas_clear() -> JSONResponse:
        """Forget the persisted pick. Next /personas/current returns the default."""
        from reachy_subconscious_expression_app.identity.personas import clear_current_persona
        return JSONResponse({"ok": True, "cleared": clear_current_persona()})

    # Active-persona routes — stubs after scope revert.
    # A separate active-mode persona store (noise-triggered convs with their own
    # provider/voice) was started then withdrawn. Keep the endpoints so old
    # bookmarks / ?for=active UI do not 404; they do not persist anything.
    @app.get("/personas/active", tags=["expression"], dependencies=_FAMILY)
    async def active_persona_current() -> JSONResponse:
        """Stub: no separate active_persona store (scope-reverted)."""
        return JSONResponse({
            "id": None,
            "note": (
                "separate active_persona store was scope-reverted; "
                "use GET /personas/current for the live persona"
            ),
        })

    @app.post("/personas/active/select", tags=["expression"], dependencies=_FAMILY,
              responses={400: _ERR_400})
    async def active_persona_select(name: str = Form(...)) -> JSONResponse:
        """Stub: does not persist a secondary persona (scope-reverted)."""
        return JSONResponse({
            "ok": False,
            "error": (
                "separate active_persona selection was scope-reverted; "
                "use POST /personas/select to set the live persona"
            ),
            "requested": name,
        }, status_code=400)

    @app.get("/signals", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def signals(request: Request) -> HTMLResponse:
        # Read-only telemetry. (The M71 simulate-wake picker moved to the
        # Motors tab along with the rest of the operator controls.)
        return _render(request, "signals", snap=src.signals_snapshot())

    @app.get("/skills", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def skills_tab(request: Request) -> HTMLResponse:
        """List discovered markdown skills + any load errors."""
        from reachy_subconscious_expression_app.identity.skills_registry import SkillRegistry
        reg = SkillRegistry()
        return _render(
            request, "skills",
            skills=reg.all(),
            errors=reg.errors(),
        )

    # /skills/{name} GET is a read of markdown content — family-tier per the
    # matrix's "every other GET" rule (tagged admin in OpenAPI for grouping,
    # but the actual sensitivity is family).
    @app.get("/skills/{name}", tags=["admin"], dependencies=_FAMILY,
             responses={404: _ERR_404})
    async def skills_get_body(name: str) -> JSONResponse:
        """Return the full markdown body of a skill — what the LLM gets when
        it calls `invoke_skill(name)`. The WebUI uses this to preview."""
        from reachy_subconscious_expression_app.identity.skills_registry import SkillRegistry
        body = SkillRegistry().body_for_llm(name)
        if body is None:
            return JSONResponse({"ok": False, "error": f"unknown skill {name!r}"},
                                 status_code=404)
        return JSONResponse({"ok": True, "name": name, "body": body})

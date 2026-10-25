"""Service-routing visibility board (``GET /routing``) — M61.

One read-only "what's actually running" board: per engine, whether the
local fallback or a network-endpoint override is live RIGHT NOW, and which
configuration layer (env / file / default) picked it.

Scope discipline (the whole point of this module):

* **Configured route, not liveness.** Every probe reuses the engine's own
  established "which backend am I using" resolution (the same code the
  speak()/express()/wake paths run) and reads ONLY env vars + local files.
  No network I/O ever happens here — the board says which backend WOULD
  serve the next request, not whether that backend is currently healthy.
* **Never raises.** Each probe is individually wrapped; a broken seam
  degrades that one row to ``kind="unknown"`` while the rest of the board
  still renders. The endpoint itself always answers 200.
* **No new write surface.** GET only; FAMILY tier (same as the Overview
  tab that embeds the board).

Row contract (stable; the Overview panel + tests consume it)::

    {engine, active_backend, kind, detail, source, severity}

    kind     ∈ local | network | noop | unavailable | unknown
    source   ∈ env | file | default | unknown
    severity ∈ info | warn

``severity`` (additive, UX pass after M61 — ``kind`` itself is unchanged):
``warn`` marks rows that need operator attention (configured but unusable —
selected-but-missing-URL, noop-due-to-typo, missing token, probe failure);
``info`` covers healthy routes AND unconfigured-by-choice rows (no agent
selected, zero bridges active) so the Overview board renders those as a
neutral "not configured" badge instead of an alarming red one.

Probe sources per engine:

    tts             tts.engines.get_engine() failover chain
                    (file ENGINE_CONFIG_FILE > env REACHY_TTS_ENGINE >
                    default piper > availability cascade); network detail
                    via the M93 ``network_status()`` (never the key).
    expression_llm  EXPRESS_LLM_MODE resolution mirroring
                    subconscious.expression_llm.make_default_llm
                    (instructor/hf = HF-router network; else noop).
    conversation    M59 live contract file (live_contracts.read_conv_backend,
                    env-redirectable REACHY_CONV_BACKEND_FILE) — what the
                    conv app PUBLISHED; falls back to the configured
                    BACKEND_PROVIDER env when no contract is published.
    wakeword_stt    guardian.orchestrator.resolve_wake_models (M67 armed-set
                    file > REACHY_WAKE_MODELS env > defaults). Always
                    on-device (pymicro/pyopen) — no network STT override
                    exists in this codebase.
    mcp_bridges     mcp_registry.MCPRegistry — enabled/registered counts +
                    the operator base config, aggregated.
    agents          agents.registry.selected_agent() (M83: a selected but
                    unconfigured agent reports ``unavailable``).
"""

from __future__ import annotations

import logging
import os
import time
from typing import Callable

log = logging.getLogger("webui.routing")

# Rendered under the panel title AND returned by the endpoint so the JSON
# consumer sees the same disclaimer the human does.
ROUTING_NOTE = "configured route; not a health check"


# ---------- per-engine probes (each may raise; build_routing_board wraps) --


def _probe_tts() -> dict:
    """Active TTS engine via the production failover chain (engines.get_engine)."""
    from reachy_subconscious_expression_app.tts import engines as tts_engines

    engine_id, _eng = tts_engines.get_engine()

    file_sel = ""
    try:
        if tts_engines.ENGINE_CONFIG_FILE.exists():
            file_sel = (
                tts_engines.ENGINE_CONFIG_FILE.read_text()
                .strip().split("\n", 1)[0].strip()
            )
    except Exception:
        file_sel = ""
    env_sel = (os.environ.get("REACHY_TTS_ENGINE") or "").strip()

    if file_sel and engine_id == file_sel:
        source = "file"
    elif env_sel and engine_id == env_sel:
        source = "env"
    else:
        source = "default"

    if engine_id == "network":
        st = tts_engines.network_status()  # M93 — never includes the key
        kind = "network"
        detail = (f"endpoint {st.get('url') or '(unset)'}; "
                  f"model {st.get('model') or 'breeze'}")
    else:
        kind = "local"
        detail = "on-device synth"

    # The configured pick lost to the availability cascade — say so
    # (and flag it: the operator configured something that can't serve).
    severity = "info"
    wanted = file_sel or env_sel
    if wanted and wanted != engine_id:
        detail += f" (configured '{wanted}' unavailable; fell back)"
        severity = "warn"
    return {"engine": "tts", "active_backend": engine_id,
            "kind": kind, "detail": detail, "source": source,
            "severity": severity}


def _probe_expression_llm() -> dict:
    """EXPRESS_LLM_MODE resolution — mirrors expression_llm.make_default_llm
    without constructing the callable (pure env read, no SDK imports)."""
    from reachy_subconscious_expression_app.llm import llm_models

    raw = os.environ.get("EXPRESS_LLM_MODE")
    mode = (raw or "noop").strip().lower()
    source = "env" if (raw or "").strip() else "default"

    if mode in ("instructor", "hf"):
        model = (os.environ.get("EXPRESS_HF_MODEL")
                 or llm_models.EXPRESSION_DEFAULT_MODEL_ID)
        has_token = bool(llm_models.hf_token())
        token_note = "HF token set" if has_token else "HF token MISSING"
        backend = ("instructor+hf-router" if mode == "instructor"
                   else "hf-inference (legacy)")
        return {"engine": "expression_llm", "active_backend": backend,
                "kind": "network", "detail": f"model {model}; {token_note}",
                "source": source,
                "severity": "info" if has_token else "warn"}
    if mode == "noop":
        return {"engine": "expression_llm", "active_backend": "noop",
                "kind": "noop",
                "detail": "ambient expression LLM disabled "
                          "(set EXPRESS_LLM_MODE=instructor to enable)",
                "source": source, "severity": "info"}
    # Unrecognised value — make_default_llm falls back to noop, loudly.
    # noop-due-to-typo: configured, but not doing what the operator asked.
    return {"engine": "expression_llm", "active_backend": "noop",
            "kind": "noop",
            "detail": f"unrecognised EXPRESS_LLM_MODE={raw!r}; "
                      "falling back to noop",
            "source": "env", "severity": "warn"}


def _probe_conversation() -> dict:
    """Realtime conversation API: the M59 published contract wins; otherwise
    report the configured BACKEND_PROVIDER (conversation app not running)."""
    from reachy_subconscious_expression_app.core import live_contracts

    data = live_contracts.read_conv_backend()
    voice_path = "unknown"
    try:
        from reachy_subconscious_expression_app.core.live_contracts import (
            published_voice_path,
        )
        voice_path = published_voice_path()
    except Exception:
        voice_path = "unknown"
    extra = {}
    if voice_path == "pipecat_unavailable":
        extra["severity"] = "warn"
    if data and data.get("backend"):
        backend = str(data["backend"])
        kind = "local" if backend == "ollama" else "network"
        bits = [str(data[k]) for k in ("display", "model", "connection_mode")
                if data.get(k)]
        return {"engine": "conversation", "active_backend": backend,
                "kind": kind,
                "detail": "; ".join(bits) or "published by conversation app",
                "source": "file", "voice_path": voice_path, **extra}

    sel = (os.environ.get("BACKEND_PROVIDER") or "").strip().lower()
    backend = sel or "huggingface"
    return {"engine": "conversation", "active_backend": backend,
            "kind": "local" if backend == "ollama" else "network",
            "detail": "configured; conversation app not running "
                      "(no backend contract published)",
            "source": "env" if sel else "default",
            "voice_path": voice_path, **extra}


def _probe_wakeword_stt() -> dict:
    """Wake-word/STT is always on-device (pymicro/pyopen) — no network STT
    override exists. Reports the M67 armed-set + which layer chose it."""
    from reachy_subconscious_expression_app.guardian.orchestrator import (
        resolve_wake_models,
    )
    from reachy_subconscious_expression_app.wakewords import armed_set

    resolved = resolve_wake_models()
    default = armed_set.effective_default(resolved)
    if armed_set.armed_override() is not None:
        source = "file"
    elif (os.environ.get("REACHY_WAKE_MODELS") or "").strip():
        source = "env"
    else:
        source = "default"
    lib = armed_set.effective_library()
    return {"engine": "wakeword_stt",
            "active_backend": f"on-device ({lib})",
            "kind": "local",
            "detail": f"{len(resolved)} wake-word(s) armed; "
                      f"default '{default}'; no network STT override",
            "source": source}


def _probe_mcp_bridges() -> dict:
    """MCP bridge registry: enabled/registered counts + base-config aggregate.
    Bridges launch as local subprocesses, so an active set is kind=local."""
    from reachy_subconscious_expression_app.integrations.mcp_registry import MCPRegistry

    reg = MCPRegistry()
    servers = reg.list_all()
    enabled = reg.list_enabled()
    base = reg.read_base_config()
    active = len(reg.aggregate_with_base().get("mcpServers", {}))
    detail = (f"{len(enabled)}/{len(servers)} registry bridges enabled; "
              f"base config {'present' if base else 'absent'}; "
              f"{active} total active")
    if active == 0:
        # Unconfigured-by-choice (nothing enabled/registered) — severity
        # stays "info" so the board shows a neutral "not configured" badge.
        return {"engine": "mcp_bridges", "active_backend": "none",
                "kind": "unavailable", "detail": detail,
                "source": "file" if reg.state_path.exists() else "default",
                "severity": "info"}
    return {"engine": "mcp_bridges",
            "active_backend": f"{active} bridge(s)",
            "kind": "local", "detail": detail,
            "source": "file" if (reg.state_path.exists() or base) else "default"}


def _probe_agents() -> dict:
    """Hermes/none agent selection — M83: selected-but-unconfigured agents
    are 'unavailable' (submit() would error until the env is injected)."""
    from reachy_subconscious_expression_app.agents import hermes as hermes_mod
    from reachy_subconscious_expression_app.agents import registry as agents_registry

    agent = agents_registry.selected_agent()
    name = getattr(agent, "name", "none")
    configured = bool(agent.is_configured())

    state = agents_registry._read_state()
    if state.get("selected") == name:
        source = "file"
    elif name != "none":
        source = "env"   # auto-picked because env-configured (HERMES_URL)
    else:
        source = "default"

    if name == "none":
        # No agent selected — unconfigured-by-choice, not a fault.
        return {"engine": "agents", "active_backend": "none",
                "kind": "noop", "detail": "no agent backend selected",
                "source": source, "severity": "info"}
    if not configured:
        # M83: selected but unusable until the env is injected — warn.
        return {"engine": "agents", "active_backend": name,
                "kind": "unavailable",
                "detail": f"selected but unconfigured "
                          f"(set {hermes_mod.HERMES_URL_ENV})",
                "source": source, "severity": "warn"}
    url_val = getattr(agent, "url", None)
    if callable(url_val):
        url_val = url_val()
    elif not url_val and hasattr(agent, "_url"):
        url_val = agent._url()
    
    key_val = None
    if hasattr(agent, "key") and callable(agent.key):
        key_val = agent.key()
    elif hasattr(agent, "_key") and callable(agent._key):
        key_val = agent._key()
    elif hasattr(agent, "api_key"):
        key_val = agent.api_key() if callable(agent.api_key) else agent.api_key
    elif hasattr(agent, "key_env"):
        key_val = os.environ.get(agent.key_env)
    else:
        key_val = os.environ.get("HERMES_API_KEY")
        
    has_key = bool(key_val)
    key_note = "key set" if has_key else "no key"
    detail = f"url {url_val}" + (f"; {key_note}" if key_note else "") if url_val else "configured"
    return {"engine": "agents", "active_backend": name,
            "kind": "network", "detail": detail, "source": source}


_PROBES: list[tuple[str, Callable[[], dict]]] = [
    ("tts", _probe_tts),
    ("expression_llm", _probe_expression_llm),
    ("conversation", _probe_conversation),
    ("wakeword_stt", _probe_wakeword_stt),
    ("mcp_bridges", _probe_mcp_bridges),
    ("agents", _probe_agents),
]

ENGINE_NAMES: tuple[str, ...] = tuple(name for name, _ in _PROBES)

_REQUIRED_KEYS = ("engine", "active_backend", "kind", "detail", "source")


def _unknown_row(engine: str, why: str) -> dict:
    return {"engine": engine, "active_backend": "unknown", "kind": "unknown",
            "detail": why, "source": "unknown", "severity": "warn"}


def _run_probe(engine: str, probe: Callable[[], dict]) -> dict:
    """Run ONE probe under the board's never-raises row contract: a raising
    probe degrades to the engine's ``unknown`` row and a malformed result is
    patched key-by-key. Shared by :func:`build_routing_board` (all rows) and
    :func:`probe_row` (single-engine consumers like the Agents tab) so the
    contract lives in exactly one place."""
    try:
        row = probe()
    except Exception:
        log.warning("routing probe %r failed", engine, exc_info=True)
        return _unknown_row(engine, "probe failed; see logs")
    if not isinstance(row, dict):
        log.warning("routing probe %r returned non-dict %r", engine, row)
        return _unknown_row(engine, "probe returned malformed row")
    for key in _REQUIRED_KEYS:
        row.setdefault(key, "unknown")
    # severity is additive (UX pass): default healthy probes to "info",
    # degraded/patched rows to "warn"; clamp anything off-vocabulary.
    if row.get("severity") not in ("info", "warn"):
        row["severity"] = "warn" if row["kind"] == "unknown" else "info"
    row["engine"] = engine  # the board's name wins; keeps testids stable
    return row


def probe_row(engine: str) -> dict:
    """One engine's board row, same contract as :func:`build_routing_board`.

    UX pass 2 — the Agents tab status card reuses the agents probe instead
    of re-deriving the verdict. Looks ``engine`` up in ``_PROBES`` at call
    time (not import time) so monkeypatched boards stay consistent. Never
    raises; an unregistered engine degrades to its ``unknown`` row."""
    for name, probe in _PROBES:
        if name == engine:
            return _run_probe(name, probe)
    return _unknown_row(engine, f"no probe registered for engine {engine!r}")


def build_routing_board() -> list[dict]:
    """All engine rows, in stable order. NEVER raises: a failing probe
    degrades to its engine's ``unknown`` row; a malformed probe result is
    patched key-by-key so the row contract always holds."""
    return [_run_probe(engine, probe) for engine, probe in _PROBES]


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY

    @app.get("/routing", tags=["webui"], dependencies=_FAMILY)
    async def routing() -> dict:
        """M61 — per-engine configured-route board (read-only; no liveness
        pings; FAMILY tier like the Overview tab that renders it)."""
        return {
            "ok": True,
            "note": ROUTING_NOTE,
            "generated_at": time.time(),
            "engines": build_routing_board(),
        }

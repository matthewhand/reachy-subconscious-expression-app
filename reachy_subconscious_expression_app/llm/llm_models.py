"""M31 — Curated LLM model catalog + current-selection persistence.

The UI exposes:
  - a dropdown of vetted "warm + tool-capable" model IDs (this file)
  - a freeform text input for custom IDs
  - a "Test" button that probes whichever ID is selected

The catalog below is the result of a live audit on 2026-05-16 against the
Hugging Face Inference Providers router (`router.huggingface.co/v1`) with
the user's HF token. Every entry passed: (a) a 'reply OK' chat-completion
roundtrip and (b) a tool-call probe that emitted a well-formed
`tool_calls[0].function` in the OpenAI shape.

`latency_ms` is the observed roundtrip from the audit. Cold start is
worse; warm steady-state is generally faster. Treat these as ballpark.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path


log = logging.getLogger("llm_models")


@dataclass(frozen=True)
class ModelEntry:
    id: str
    label: str
    tier: str       # "fast" | "medium" | "slow" | "reasoning"
    params: str     # eg "8B", "70B", "1.1T"
    latency_ms: int
    notes: str = ""


# Audit date: 2026-05-16. All these passed live tool-call probes on HF router.
CURATED_MODELS: tuple[ModelEntry, ...] = (
    # ---- Fast tier (<1.5 s observed roundtrip on warm HF router) ----
    ModelEntry("meta-llama/Llama-3.3-70B-Instruct",        "Llama 3.3 70B Instruct",      "fast", "70B",  650,
               "Meta. Solid all-rounder, fast, well-tested for tool-calls."),
    ModelEntry("openai/gpt-oss-20b",                       "OpenAI gpt-oss 20B",          "fast", "20B",  830,
               "OpenAI open-weight. Light + quick."),
    ModelEntry("google/gemma-4-26B-A4B-it",                "Gemma 4 26B-A4B Instruct",    "fast", "26B", 1010,
               "Google. MoE."),
    ModelEntry("Qwen/Qwen3-Coder-30B-A3B-Instruct",        "Qwen3 Coder 30B A3B",         "fast", "30B", 1280,
               "Code-leaning; still handles general tool-calls fine."),
    ModelEntry("moonshotai/Kimi-K2.6",                     "Kimi K2.6",                   "fast", "1.1T",1260,
               "Moonshot. Massive params, surprisingly fast warm."),
    ModelEntry("Qwen/Qwen3-4B-Instruct-2507",              "Qwen3 4B Instruct",           "fast", "4B",  1350,
               "Tiny + fast. Good for the expression LLM."),

    # ---- Medium tier (1.5-3 s) ----
    ModelEntry("zai-org/GLM-5.1",                          "GLM 5.1",                     "medium", "754B", 1510,
               "Zhipu. Big model, recent."),
    ModelEntry("google/gemma-4-31B-it",                    "Gemma 4 31B Instruct",        "medium", "33B", 1590,
               "Google."),
    ModelEntry("Qwen/Qwen3-Coder-Next",                    "Qwen3 Coder Next",            "medium", "?",   1670,
               "Frontier Qwen code model."),
    ModelEntry("deepseek-ai/DeepSeek-V4-Flash",            "DeepSeek V4 Flash",           "medium", "158B",1840,
               "DeepSeek's fast tier of V4."),
    ModelEntry("Qwen/Qwen3.6-35B-A3B",                     "Qwen3.6 35B-A3B",             "medium", "36B", 1850,
               "Qwen MoE."),
    ModelEntry("openai/gpt-oss-120b",                      "OpenAI gpt-oss 120B",         "medium", "120B",2510,
               "Larger open-weight from OpenAI."),
    ModelEntry("stepfun-ai/Step-3.5-Flash",                "Step 3.5 Flash",              "medium", "?",   2830,
               "StepFun."),

    # ---- Slow tier (3-5 s) ----
    ModelEntry("deepseek-ai/DeepSeek-V4-Pro",              "DeepSeek V4 Pro",             "slow", "862B",3130,
               "DeepSeek frontier tier."),
    ModelEntry("deepseek-ai/DeepSeek-V3.2",                "DeepSeek V3.2",               "slow", "?",   3750,
               "Previous-gen DeepSeek; still strong at tools."),
    ModelEntry("MiniMaxAI/MiniMax-M2.7",                   "MiniMax M2.7",                "slow", "?",   3860,
               "MiniMax."),

    # ---- Reasoning tier (slowest; emits chain-of-thought) ----
    ModelEntry("deepseek-ai/DeepSeek-R1",                  "DeepSeek R1 (reasoning)",     "reasoning","?",15150,
               "Reasoning model. Slow but very capable on hard tool-call planning."),
)


DEFAULT_MODEL_ID = "meta-llama/Llama-3.3-70B-Instruct"

# M9 — expression LLM defaults to the fastest reliable model from the
# expression-task audit (2026-05-16): 5/5 valid JSON, 1.2 s avg roundtrip.
EXPRESSION_DEFAULT_MODEL_ID = "google/gemma-4-26B-A4B-it"


def hf_router_base_url() -> str:
    """Return the HF Inference Providers router endpoint URL.

    Hardcoded to https://router.huggingface.co/v1 unless overridden via
    `HF_ROUTER_BASE_URL` env. Useful if HF changes the domain or the
    user wants to point at a self-hosted compat shim.
    """
    import os
    return os.environ.get("HF_ROUTER_BASE_URL", "https://router.huggingface.co/v1")


def _is_hf_bearer(tok: str) -> bool:
    """True if ``tok`` looks like an HF token, not a LiteLLM / OpenAI sk- key.

    Same policy as the realtime chokepoint
    (:mod:`..conversation.huggingface_realtime`): the LiteLLM
    ``OPENAI_API_KEY`` is sk- shaped and must never be sent to the HF
    router — it just burns a request and comes back 401 invalid_api_key.
    """
    t = (tok or "").strip()
    if not t:
        return False
    if t.startswith("sk-"):
        log.error(
            "refusing a sk- token for the HF router "
            "(OPENAI_API_KEY is LiteLLM-only)"
        )
        return False
    return True


def hf_token() -> str | None:
    """Resolve the HF token: env wins, ~/.cache/huggingface/token is fallback.

    Rejects sk- shaped (LiteLLM / OpenAI) keys at this chokepoint — a
    rejected env token falls through to the file; a rejected file token
    resolves to None. Distinguishes FileNotFoundError (no token configured
    — return None silently) from PermissionError (file exists but
    unreadable — log + return None).
    """
    import os
    env = (os.environ.get("HF_TOKEN") or "").strip()
    if _is_hf_bearer(env):
        return env
    token_file = Path.home() / ".cache" / "huggingface" / "token"
    try:
        val = token_file.read_text().strip()
    except FileNotFoundError:
        return None
    except PermissionError:
        log.warning("HF token file at %s is not readable (check permissions)", token_file)
        return None
    except Exception as e:
        log.warning("HF token file unreadable: %s", e)
        return None
    return val if _is_hf_bearer(val) else None


OPENAI_PUBLIC_BASE = "https://api.openai.com/v1"


def analysis_endpoint() -> dict:
    """Determine if local LLM or cloud HF router should be used for analysis.

    Returns dict with keys: is_local, base_url, api_key, model, mode.

    LAN / device scope never fall through to a public cloud default. If
    those scopes have no configured URL, return an empty endpoint (fail
    closed). The public OpenAI base applies only in cloud scope.
    """
    from ..core import processing_scope as ps

    scope = ps.current()
    configured_url = (
        (os.environ.get("LOCAL_LLM_URL") or "").strip()
        or (os.environ.get("OPENAI_BASE_URL") or "").strip()
        or (ps.lan_base_url() or "")
    ).rstrip("/")
    wants_local = (
        os.environ.get("CONVERSATION_BACKEND") == "local"
        or bool((os.environ.get("LOCAL_LLM_URL") or "").strip())
        or bool((os.environ.get("OPENAI_BASE_URL") or "").strip())
    )

    def _local_payload(base_url: str) -> dict:
        api_key = (
            (os.environ.get("LOCAL_LLM_API_KEY") or "").strip()
            or (os.environ.get("OPENAI_API_KEY") or "").strip()
        )
        if not api_key and base_url and "api.openai.com" not in base_url:
            # LAN / on-device OpenAI-compatible servers often skip auth.
            api_key = "sk-local"
        model = (
            os.environ.get("LOCAL_LLM_MODEL")
            or os.environ.get("REACHY_EXPRESS_LLM_MODEL")
            or os.environ.get("REACHY_LAN_LLM_MODEL")
            or "qwen3.8-27b"
        )
        return {
            "is_local": True,
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "mode": "md_json",
        }

    if scope == "device":
        url = (ps.device_llm_url() or configured_url).rstrip("/")
        if not url:
            log.warning(
                "analysis_endpoint: device scope has no on-device LLM URL "
                "configured; skip"
            )
            return _local_payload("")
        return _local_payload(url)

    if scope == "lan":
        if not configured_url:
            log.warning(
                "analysis_endpoint: lan scope has no LAN LLM URL configured; "
                "fail closed (no cloud default)"
            )
            return _local_payload("")
        return _local_payload(configured_url)

    if wants_local:
        base_url = configured_url or OPENAI_PUBLIC_BASE
        return _local_payload(base_url)

    base_url = hf_router_base_url()
    api_key = hf_token() or ""
    model = (
        os.environ.get("EXPRESS_HF_MODEL")
        or EXPRESSION_DEFAULT_MODEL_ID
    )
    return {
        "is_local": False,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "mode": "tools",
    }


def analysis_client(model: str | None = None, timeout_s: float = 20.0,
                    max_retries: int | None = None):
    """Return (instructor_client, chosen_model) for analysis tasks.

    ``max_retries`` (issue #61) caps the OpenAI client's own transport
    retries (its default is 2); None keeps the SDK default.

    When mode is 'md_json', uses instructor.from_openai(..., mode=instructor.Mode.MD_JSON).
    When mode is 'tools', uses instructor.from_openai(..., mode=instructor.Mode.TOOLS).
    """
    ep = analysis_endpoint()
    base_url = ep["base_url"]
    api_key = ep["api_key"]
    chosen_model = model or ep["model"]
    mode = ep["mode"]

    if not base_url:
        raise ValueError("No LLM base URL configured (fail closed)")
    if not api_key:
        raise ValueError("No API key available for analysis endpoint")

    import instructor
    from openai import OpenAI

    retry_kw = {} if max_retries is None else {"max_retries": max(0, int(max_retries))}
    if mode == "md_json":
        client = instructor.from_openai(
            OpenAI(base_url=base_url, api_key=api_key, timeout=timeout_s, **retry_kw),
            mode=instructor.Mode.MD_JSON,
        )
    else:
        client = instructor.from_openai(
            OpenAI(base_url=base_url, api_key=api_key, timeout=timeout_s, **retry_kw),
            mode=instructor.Mode.TOOLS,
        )
    return client, chosen_model


# ---- persistence ---------------------------------------------------------

DEFAULT_STATE_FILE = (
    Path.home() / "reachy-subconscious-expression-app"
    / "external_profiles" / "subconscious_expression"
    / "llm_model_state.json"
)


def read_current_model(state_path: Path | None = None) -> str:
    """Returns the active model id. Order: env MODEL_NAME → state file → default."""
    import os
    env = os.environ.get("MODEL_NAME")
    if env:
        return env
    p = state_path or DEFAULT_STATE_FILE
    if p.exists():
        try:
            data = json.loads(p.read_text())
            mid = data.get("model_id")
            if mid:
                return mid
        except Exception:
            log.warning("llm_model_state unreadable; using default")
    return DEFAULT_MODEL_ID


def write_current_model(model_id: str, state_path: Path | None = None) -> None:
    """Persist `model_id` as the active selection. Free-form, no whitelist check."""
    p = state_path or DEFAULT_STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(json.dumps({"model_id": model_id}, indent=2))
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)


def list_curated() -> list[dict]:
    """Return curated catalog as list of dicts (JSON-friendly for templates)."""
    return [asdict(m) for m in CURATED_MODELS]


def is_curated(model_id: str) -> bool:
    return any(m.id == model_id for m in CURATED_MODELS)


# ---- measured-latency overlay --------------------------------------------

LATENCY_STATE_FILE = (
    Path.home() / "reachy-subconscious-expression-app"
    / "external_profiles" / "subconscious_expression"
    / "llm_latency_state.json"
)


def _classify_tier(latency_ms: int) -> str:
    """Bucket a measured latency into a tier. The thresholds match the
    catalog's hand-tiering: <1500 fast, <3000 medium, <6000 slow, else reasoning."""
    if latency_ms < 1500:
        return "fast"
    if latency_ms < 3000:
        return "medium"
    if latency_ms < 6000:
        return "slow"
    return "reasoning"


def read_measured_latencies(state_path: Path | None = None) -> dict[str, dict]:
    """Return persisted {model_id: {latency_ms, tier, measured_at}} dict."""
    p = state_path or LATENCY_STATE_FILE
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text()) or {}
    except Exception:
        return {}


def write_measured_latency(
    model_id: str,
    latency_ms: int,
    state_path: Path | None = None,
) -> str:
    """Record a fresh measurement; returns the assigned tier."""
    import time as _t
    p = state_path or LATENCY_STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    data = read_measured_latencies(p)
    tier = _classify_tier(latency_ms)
    data[model_id] = {
        "latency_ms": int(latency_ms),
        "tier": tier,
        "measured_at": int(_t.time()),
    }
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(json.dumps(data, indent=2))
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)
    return tier


def list_curated_with_measurements(state_path: Path | None = None) -> list[dict]:
    """Catalog dicts overlaid with the latest measurement (if any).

    The static `latency_ms`/`tier` from CURATED_MODELS becomes the *baseline*;
    a `measured_latency_ms` / `measured_tier` / `measured_at` is added when
    the user has hit Test on that model.
    """
    overlay = read_measured_latencies(state_path)
    rows: list[dict] = []
    for m in CURATED_MODELS:
        row = asdict(m)
        meas = overlay.get(m.id)
        if meas:
            row["measured_latency_ms"] = meas["latency_ms"]
            row["measured_tier"] = meas["tier"]
            row["measured_at"] = meas["measured_at"]
        rows.append(row)
    return rows

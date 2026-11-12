"""Read-only state sources for the WebUI.

All functions are pure read: parse files / env vars and return dicts the
Jinja templates can iterate. No writes; no SDK calls. Side-effect free.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


HOME = Path.home()
# STATUS.md lives in ~/reachy-boot/ after the M51 org-tidy moves. Env-overridable
# so tests + dev branches can point elsewhere without patching the module.
STATUS_MD = Path(os.environ.get(
    "REACHY_STATUS_MD",
    str(HOME / "reachy-boot" / "STATUS.md"),
))

# Prefer our bundled wakeword models (M7) over the refs copy; fall back to refs.
_BUNDLED_WAKEWORDS = (
    Path(__file__).resolve().parent.parent / "wakewords" / "models"
)
_REFS_WAKEWORDS = (
    HOME / "refs" / "reachy_mini_home_assistant"
    / "reachy_mini_home_assistant" / "wakewords"
)
WAKEWORDS_DIR = _BUNDLED_WAKEWORDS if _BUNDLED_WAKEWORDS.exists() else _REFS_WAKEWORDS


# ---------- milestones ----------------------------------------------------

@dataclass
class Milestone:
    id: str
    status: str  # "✅" | "🔨" | "⬜" | "🚧"
    title: str
    one_line: str


_STATUS_LEGEND = {
    "✅": ("done", "ok"),
    "🔨": ("in-progress", "wip"),
    "⬜": ("todo", "todo"),
    "🚧": ("BLOCKED", "blocked"),
}


def status_legend() -> list[tuple[str, str, str]]:
    """Return [(emoji, label, css_class), ...]."""
    return [(emoji, label, css) for emoji, (label, css) in _STATUS_LEGEND.items()]


def _clean(text: str) -> str:
    return re.sub(r"\*\*", "", text).strip()


_status_cache: tuple[float, list] = (0.0, [])


def _parse_milestones(text: str) -> list[Milestone]:
    """Parse the canonical milestone table out of STATUS.md text."""
    rows: list[Milestone] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 4:
            continue
        mid = _clean(cells[0])
        # First cell must look like a milestone id (M1, M1.5, M19, etc).
        if not re.match(r"^M\d+(\.\d+)?$", mid):
            continue
        status = _clean(cells[1])
        title = _clean(cells[2])
        one_line = _clean(cells[3]) if len(cells) > 3 else ""
        if status not in _STATUS_LEGEND:
            continue
        rows.append(Milestone(id=mid, status=status, title=title, one_line=one_line))
    return rows


def milestones_from_status() -> list[Milestone]:
    """Parse the canonical milestone table out of STATUS.md.

    Caches by mtime so repeated calls within a second are free.
    Tolerates absent file (returns empty list) and rows that don't match.
    """
    global _status_cache
    try:
        if not STATUS_MD.exists():
            return _status_cache[1]
        mtime = STATUS_MD.stat().st_mtime
        if mtime == _status_cache[0]:
            return _status_cache[1]
        result = _parse_milestones(STATUS_MD.read_text())
        _status_cache = (mtime, result)
        return result
    except Exception:
        return _status_cache[1]


def current_milestone() -> Milestone | None:
    """Return the first 🔨 in-progress milestone, or None."""
    for m in milestones_from_status():
        if m.status == "🔨":
            return m
    return None


# ---------- wake-words ----------------------------------------------------

@dataclass
class WakeWord:
    name: str
    library: str  # "microWakeWord" | "openWakeWord"
    selected: bool
    is_stop: bool = False
    # M67 — interactive Wake Words tab fields. Defaults keep the legacy
    # wake_words(selected_name=...) callers byte-compatible.
    armed: bool = False
    is_default: bool = False
    broken: bool = False
    broken_reason: str = ""
    mode: str = ""  # display-only, via capabilities.wake_mode_for (M64 seam)


def _wakeword_library(json_path: Path) -> str:
    """Read 'type' from a wakeword config json; default to microWakeWord."""
    import json
    try:
        cfg = json.loads(json_path.read_text())
        kind = cfg.get("type", "")
        if kind in ("microWakeWord", "openWakeWord"):
            return kind
    except Exception:
        pass
    return "microWakeWord"


def wake_words(selected_name: str = "okay_nabu",
               armed_names: set[str] | None = None,
               default_name: str | None = None,
               library: str | None = None) -> list[WakeWord]:
    """List bundled wake words discovered in WAKEWORDS_DIR.

    Each is a .json + .tflite pair. Names ending in 'stop' are stop-words.

    If library given, only those matching the (configurable) engine pref.

    M67 — when ``armed_names`` is given (the interactive tab), each row also
    carries armed / is_default / broken(+reason) / mode; ``selected`` then
    mirrors ``armed`` so legacy template classes keep highlighting the live
    set. Legacy callers passing only ``selected_name`` are unchanged.
    """
    from reachy_subconscious_expression_app.core.capabilities import wake_mode_for
    from reachy_subconscious_expression_app.wakewords.armed_set import (
        BROKEN_MODELS,
    )
    if not WAKEWORDS_DIR.exists():
        return []
    items: list[WakeWord] = []
    json_paths = list(WAKEWORDS_DIR.glob("*.json"))
    if library == "openWakeWord":
        json_paths += list((WAKEWORDS_DIR / "openWakeWord").glob("*.json"))
    for json_path in sorted(json_paths):
        name = json_path.stem
        if name == "openWakeWord":
            continue
        lib = _wakeword_library(json_path)
        if library is not None and lib != library:
            continue
        armed = (name in armed_names) if armed_names is not None else False
        items.append(WakeWord(
            name=name,
            library=lib,
            selected=(armed if armed_names is not None
                      else name == selected_name),
            is_stop=(name == "stop"),
            armed=armed,
            is_default=(name == default_name),
            broken=(name in BROKEN_MODELS),
            broken_reason=BROKEN_MODELS.get(name, ""),
            mode=wake_mode_for(name),
        ))
    return items


# ---------- backends ------------------------------------------------------

@dataclass
class Backend:
    name: str
    label: str
    needs_key: bool
    on_device: bool
    selected: bool
    notes: str


def _selected_backend() -> str:
    """Resolve currently-selected conv backend from env or provider_mode."""
    conv_backend = (os.environ.get("CONVERSATION_BACKEND") or "").strip().lower()
    if conv_backend in ("local", "local_pipeline"):
        return "local"
    try:
        from ..core.provider_mode import desired_llm_backend
        desired = (desired_llm_backend() or "").strip().lower()
        if desired in ("local", "local_pipeline"):
            return "local"
        if desired:
            return desired
    except Exception:
        pass
    return (os.environ.get("BACKEND_PROVIDER") or "huggingface").strip().lower()


def backends() -> list[Backend]:
    sel = _selected_backend()
    try:
        from ..conversation import remote_stt
        local_label = f"Local Pipeline ({remote_stt.primary_label()} + LiteLLM + Breeze)"
        local_notes = remote_stt.stack_notes()
    except Exception:
        local_label = "Local Pipeline (STT + LiteLLM + Breeze)"
        local_notes = (
            "100% local LAN stack: configurable STT, LiteLLM, and Breeze TTS. "
            "Zero Hugging Face cloud dependency."
        )
    return [
        Backend(
            name="local", label=local_label,
            needs_key=False, on_device=True, selected=(sel == "local"),
            notes=local_notes,
        ),
        Backend(
            name="huggingface", label="Hugging Face (deployed)",
            needs_key=False, on_device=False, selected=(sel == "huggingface"),
            notes="Hosted HF realtime. Uses HF_TOKEN only (classic hf_…; "
                  "oauth hub-cache tokens 401)."
        ),
        Backend(
            name="openai", label="OpenAI-compatible Realtime",
            needs_key=True, on_device=False, selected=(sel == "openai"),
            notes="Stock OpenAI Realtime path. OPENAI_API_KEY here is a "
                  "LiteLLM proxy bearer and MUST be paired with "
                  "OPENAI_BASE_URL — not an api.openai.com key. Live "
                  "deploy uses Hugging Face, not this backend."
        ),
        Backend(
            name="gemini", label="Gemini Live",
            needs_key=True, on_device=False, selected=(sel == "gemini"),
            notes="Requires GEMINI_API_KEY."
        ),
        Backend(
            name="ollama", label="Local Ollama",
            needs_key=False, on_device=True, selected=(sel == "ollama"),
            notes="phi-3-mini / llama-3.2. Heavy on the Pi."
        ),
    ]


# ---------- tools ---------------------------------------------------------

@dataclass
class Tool:
    name: str
    signature: str
    badge: str  # "🤖" | "☁️" | "🔀"
    note: str = ""

    @property
    def badge_type(self) -> str:
        """CSS-safe badge type string derived from badge emoji."""
        return {"🤖": "on-device", "☁️": "cloud"}.get(self.badge, "switch")


def tools_by_thread() -> dict[str, list[Tool]]:
    """The hard-coded tool inventory across three threads. Static for M2.

    Source of truth is DESIGN.md; if you change tools there, mirror here.
    """
    return {
        "conscious": [
            Tool("desire_intent", "desire_intent(intent, prosody, intensity)", "🔀",
                 "Preferred: high-level intent; subconscious picks the primitive."),
            Tool("desire_dance", "desire_dance(name, intensity)", "🔀",
                 "Specific dance by name. Validated server-side."),
            Tool("desire_emotion", "desire_emotion(name, intensity)", "🔀",
                 "Specific emotion by name. Validated server-side."),
            Tool("list_dances", "list_dances() -> [{name, description}, ...]", "🤖",
                 "Discovery: 20 entries from reachy_mini_dances_library."),
            Tool("list_emotions", "list_emotions() -> [{name, description}, ...]", "🤖",
                 "Discovery: 81 entries from pollen-robotics/reachy-mini-emotions-library."),
            Tool("list_wake_words", "list_wake_words()", "🤖",
                 "Bundled wake-words discoverable for runtime selection."),
            Tool("camera", "camera() -> image", "☁️",
                 "Frame sent to backend for vision."),
            Tool("set_head_tracking", "set_head_tracking(enabled: bool)", "🤖",
                 "Toggle the head-track loop (M18)."),
            Tool("sleep", "sleep(reason: str)", "🤖",
                 "Tear down conscious + subconscious; wake via wake-word."),
            Tool("delegate_to_hermes_core", "delegate_to_hermes_core(task: str) -> dict", "🔀",
                 "Core Hermes (HERMES_CORE_URL) with 10 MCP tools (OpenSwarm, Home Assistant, Notion, Asana, WordPress, VirusTotal, WolframAlpha, Brave search, Kanban, Notes)."),
            Tool("delegate_to_hermes_secondary", "delegate_to_hermes_secondary(task: str) -> dict", "🔀",
                 "Secondary Hermes (HERMES_SECONDARY_URL) for auxiliary / legacy DevOps automation."),
            Tool("delegate_to_agent", "delegate_to_agent(task: str) -> dict", "🔀",
                 "Delegate to active background AI agent (synchronous await)."),
            Tool("submit_agent_task", "submit_agent_task(task: str) -> dict", "🔀",
                 "Submit task asynchronously to active agent (spoken notification upon completion)."),
        ],
        "subconscious": [
            Tool("drain_desires_queue", "drain_desires_queue()", "🤖",
                 "FIFO, single-execution. Presence loop composes underneath."),
            Tool("run_expression_llm", "run_expression_llm(history) -> MotionPlan", "☁️",
                 "Gated: only when state ∈ {SPEAKING, THINKING}."),
            Tool("registry.pick_for_intent", "pick_for_intent(intent, prosody, hist)", "🤖",
                 "Rules v1; LLM later. Maps intent → primitive name."),
            Tool("presence_loop_tick", "presence_loop_tick() @ 30 Hz", "🤖",
                 "Breathing, micro-nods, gaze hold."),
            Tool("execute_motion_plan", "execute_motion_plan(plan)", "🤖", ""),
            Tool("compose_with_presence", "compose_with_presence(plan, presence)", "🤖", ""),
            Tool("blend_to", "blend_to(pose, ms)", "🤖", ""),
            Tool("face_track_step", "face_track_step()", "🤖", "M18 head-tracking."),
            Tool("clamp_to_sdk_limits", "clamp_to_sdk_limits(pose)", "🤖",
                 "Body yaw, head pitch/roll, |body_yaw - head_yaw| ≤ 65°."),
        ],
        "guardian": [
            Tool("watch_inactivity", "watch_inactivity()", "🤖",
                 "Sleeps if last_user_event_age > T_idle_sleep."),
            Tool("on_wake_event", "on_wake_event(model_name)", "🤖",
                 "Fired by the always-on wake-word listener."),
            Tool("enter_sleeping", "enter_sleeping(reason)", "🤖",
                 "Stops head-track, drains motion, de-energizes motors."),
            Tool("wake_to_listening", "wake_to_listening()", "🤖",
                 "Energize motors, spawn conscious + subconscious."),
            Tool("spawn_conscious", "spawn_conscious()", "🤖", ""),
            Tool("spawn_subconscious", "spawn_subconscious()", "🤖", ""),
            Tool("stop_thread", "stop_thread(name, timeout)", "🤖", ""),
            Tool("energize_motors", "energize_motors()", "🤖", "SDK enable_motors()."),
            Tool("de_energize_motors", "de_energize_motors()", "🤖", "SDK disable_motors()."),
        ],
    }


# ---------- prompts -------------------------------------------------------

DATA_DIR = Path(__file__).resolve().parent / "data"
CHAT_PROMPT_FILE = DATA_DIR / "prompts" / "chat_default.txt"
EXPRESS_PROMPT_FILE = DATA_DIR / "prompts" / "express_default.txt"

# UX pass 2 — pristine stock copies for "Reset to default". The live files
# above double as the SAVE TARGET (/prompts/save overwrites them in place),
# so before these snapshots existed an edited prompt's stock text survived
# only in git. The ``.stock.txt`` twins are never written by any code path —
# read-only package data backing the Reset button.
CHAT_PROMPT_STOCK_FILE = DATA_DIR / "prompts" / "chat_default.stock.txt"
EXPRESS_PROMPT_STOCK_FILE = DATA_DIR / "prompts" / "express_default.stock.txt"


@dataclass
class Prompt:
    name: str
    path: Path
    text: str
    used_by: str
    deploy_note: str
    default_text: str = ""  # pristine stock text ("" if snapshot missing)


def prompts() -> list[Prompt]:
    return [
        Prompt(
            name="Chat prompt",
            path=CHAT_PROMPT_FILE,
            text=CHAT_PROMPT_FILE.read_text() if CHAT_PROMPT_FILE.exists() else "",
            used_by="backend realtime LLM (HF / OpenAI / Gemini)",
            deploy_note="Takes effect on next chat-thread restart.",
            default_text=(CHAT_PROMPT_STOCK_FILE.read_text()
                          if CHAT_PROMPT_STOCK_FILE.exists() else ""),
        ),
        Prompt(
            name="Express prompt",
            path=EXPRESS_PROMPT_FILE,
            text=EXPRESS_PROMPT_FILE.read_text() if EXPRESS_PROMPT_FILE.exists() else "",
            used_by="expression LLM in subconscious thread (M9)",
            deploy_note="Re-read every call — edits take effect immediately.",
            default_text=(EXPRESS_PROMPT_STOCK_FILE.read_text()
                          if EXPRESS_PROMPT_STOCK_FILE.exists() else ""),
        ),
    ]


# ---------- live signals --------------------------------------------------
# Activity marker path is centralized (env-overridable). Keep SIGNALS_FILE as
# a call-time property so tests can monkeypatch announce_marker_path / env.


def _signals_file() -> Path:
    from reachy_subconscious_expression_app.core.announce_marker import (
        announce_marker_path,
    )
    return announce_marker_path()


# Back-compat alias: some callers may read ``state_source.SIGNALS_FILE``.
# Prefer ``_signals_file()`` / announce_marker so env overrides apply.
from reachy_subconscious_expression_app.core.announce_marker import (
    DEFAULT_ANNOUNCE_MARKER as SIGNALS_FILE,
)


def _recency_weights(names: list[str]) -> list[float]:
    """M66 — decayed selection weights for `names` (parallel list, rounded).

    Best-effort: any recency-layer failure degrades to uniform 1.0s so the
    signals tab never breaks over the anti-repetition store."""
    try:
        from reachy_subconscious_expression_app.expression.recency import default_store
        return [round(w, 4) for w in default_store().weights(names)]
    except Exception:
        return [1.0] * len(names)


def signals_snapshot() -> dict:
    """Best-effort live view for /ws/state ``signals`` block."""
    last_announce = None
    try:
        from reachy_subconscious_expression_app.core.announce_marker import (
            read_announce_marker,
        )
        last_announce = read_announce_marker(path=_signals_file())
    except Exception:
        last_announce = None

    # Live guardian lifecycle (replaces the old "M5+ not yet wired" placeholder).
    # Match _state_guardian: missing/empty → "unknown" (never null), so WS
    # signals.current_state and GET /state guardian.state stay one truth.
    current_state: str | None = "unknown"
    guard_mode_engaged = False
    try:
        from reachy_subconscious_expression_app.core.live_contracts import (
            read_live_guardian_state,
        )
        # Issue #56 (C6): stale / stopped guardian → "unknown" (offline).
        gs = read_live_guardian_state()
        if isinstance(gs, dict) and gs.get("state"):
            current_state = str(gs["state"])
            guard_mode_engaged = gs.get("guard_mode_engaged") is True
        else:
            current_state = "unknown"
    except Exception:
        current_state = "unknown"

    # M27 v2 — live mood (valence/arousal/engagement) + top categories
    mood_block: dict | None = None
    try:
        from reachy_subconscious_expression_app.expression.mood_state import default_state
        from reachy_subconscious_expression_app.expression.primitive_tags import (
            categories_for_mood, pool_for_mood,
        )
        mood = default_state().snapshot()
        candidates = pool_for_mood(mood, top_n=3)[:12]
        mood_block = {
            "valence": round(mood.valence, 3),
            "arousal": round(mood.arousal, 3),
            "engagement": round(mood.engagement, 3),
            # categories_for_mood returns plain category-name strings — the
            # old `c.name` projection raised AttributeError on every tick and
            # the except below silently nulled the whole mood block (latent
            # since M27 v2; surfaced by the M66 candidate_weights tests).
            "top_categories": list(categories_for_mood(mood, top_n=3)),
            "candidate_primitives": candidates,
            # M66 — recency-decayed selection weights, parallel to
            # candidate_primitives, so the Signals mood card can show WHY
            # a candidate is currently deprioritised. Additive key; falls
            # back to uniform 1.0s if the recency layer is unavailable.
            "candidate_weights": _recency_weights(candidates),
        }
    except Exception:
        # Don't let mood-read crash the signals tab.
        pass

    # M36 — motor-controller state. File-backed contract written by the
    # subconscious-body service (`motion_executor` + `service.py`).
    # Best-effort read; gracefully None if the service is off or the file
    # hasn't been created yet.
    motor_controller: dict | None = None
    current_motion: str | None = None
    try:
        from reachy_subconscious_expression_app.subconscious.motor_state import (
            read_state as _read_motor_state,
        )
        motor_controller = _read_motor_state()
        if motor_controller is not None:
            # Derive a UI-friendly "remaining seconds" from started_at + duration_s.
            started_at = motor_controller.get("started_at")
            duration_s = motor_controller.get("duration_s")
            if started_at is not None and duration_s is not None:
                import time as _t
                elapsed = max(0.0, _t.monotonic() - float(started_at))
                remaining = max(0.0, float(duration_s) - elapsed)
                motor_controller["remaining_s"] = round(remaining, 2)
            else:
                motor_controller["remaining_s"] = None
            prim = motor_controller.get("current_primitive")
            if prim:
                current_motion = str(prim)
    except Exception:
        # Never let the motor-state read crash signals.
        motor_controller = None

    # M41 — live joint positions for the 3D Reachy Mini widget. Same
    # file-backed best-effort pattern as motor_controller above; absent when
    # the watchdog isn't running (motor service off) and the JS falls back to
    # the neutral pose.
    joint_positions: dict | None = None
    try:
        from reachy_subconscious_expression_app.subconscious.motor_state import (
            read_joint_positions as _read_joint_positions,
        )
        joint_positions = _read_joint_positions()
    except Exception:
        joint_positions = None

    return {
        "current_state": current_state,
        "guard_mode_engaged": guard_mode_engaged,
        "current_motion": current_motion,
        "recent_desires": [],
        "recent_transitions": [],
        "last_announce": last_announce,
        "mood": mood_block,
        "motor_controller": motor_controller,
        "joint_positions": joint_positions,
    }

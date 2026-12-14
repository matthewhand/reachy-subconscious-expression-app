"""Pydantic response schemas and OpenAPI tag metadata for the WebUI HTTP API."""

from __future__ import annotations

from pydantic import BaseModel


class ErrorResponse(BaseModel):
    """Shared 4xx response shape across the WebUI HTTP API.

    Every error-returning route in this module returns
    `{"ok": False, "error": "...", "hint": "..."}`. Declaring this model
    on routes via `responses={400: {"model": ErrorResponse, ...}}` lets
    OpenAPI surface it so clients can generate typed error handlers.
    """

    ok: bool = False
    error: str
    hint: str | None = None


tags_metadata = [
    {"name": "notifications",
     "description": "HA-compatible notify endpoints, pre-prompts, quiet mode + batch toggles."},
    {"name": "expression",
     "description": "Voice/persona/narrator routes that drive the body and TTS output."},
    {"name": "state",
     "description": "Liveness probe + live state feed (WebSocket /ws/state, /health)."},
    {"name": "control",
     "description": "Process lifecycle — sleep / wake the guardian."},
    {"name": "admin",
     "description": "Configuration writes — credentials, MCP bridges, backends, agents, prompts, skills."},
    {"name": "primitives",
     "description": "Machine-readable catalog of dance + emotion primitives and mood categories."},
    {"name": "webui",
     "description": "HTML pages that render the management UI (one per nav tab)."},
]


class _StateSubconscious(BaseModel):
    alive: bool
    tick_interval_s: float
    queue_depth: int
    current_primitive: str | None
    kind: str | None
    started_at: float | None
    duration_s: float | None
    completed_count: int
    # None = unknown (no fresh motor-state record and the daemon could not
    # be asked) — never guess "at rest".
    motors_at_rest: bool | None
    motors_rest_source: str | None = None  # "daemon" | "file" | None
    holding_for_silence: bool | None  # M47 future; null until wired


class _StateConscious(BaseModel):
    alive: bool
    last_heartbeat_ts: float | None
    session_id: str | None


class _StateGuardian(BaseModel):
    state: str  # SLEEPING / IDLE / LISTENING / unknown
    wake_word_armed: bool | None  # null when the guardian file is missing
    online: bool | None = None
    liveness: str | None = None
    updated_at: float | None = None
    guard_mode_engaged: bool = False
    sleep_locked: bool = False
    timed_sleep_remaining_s: int | None = None
    motor_estop: bool = False
    wake_origin: str | None = None
    person_absent_s: float | None = None


class _StateConvBackend(BaseModel):
    """M59.3 — which realtime API the conversation app is using."""

    backend: str
    display: str | None
    model: str | None
    connection_mode: str | None


class _StateTranscriptEvent(BaseModel):
    """M59.2 — one heard-utterance + its LLM categorisation row."""

    ts: float | None
    role: str | None
    text: str | None
    intent: str | None
    primitives: list[str]
    intensity: float | None
    model: str | None
    latency_s: float | None
    announce_text: str | None


class _StateMood(BaseModel):
    valence: float
    arousal: float
    engagement: float
    last_decay_at: float | None
    top_categories: list[str] = []
    candidate_primitives: list[str] = []
    candidate_weights: list[float] = []


class _StateQueue(BaseModel):
    backend: str  # "jsonl" | "mqtt"
    pending: int
    delivered_count: int | None
    urgent_pending: int


class _StateQuiet(BaseModel):
    active: bool
    until: float | None
    seconds_remaining: int | None


class _StatePersona(BaseModel):
    id: str
    name: str


class _StateAmbientNoise(BaseModel):
    """M50.3 — live ambient-noise snapshot read from the M50.1 file."""

    ts: float | None
    rms_now: float | None
    rms_5min_avg: float | None
    rms_30min_avg: float | None
    classification: str  # silent | quiet | normal | loud | very_loud
    suppressed: bool
    samples_n: int | None
    thresholds: dict[str, float] | None


class _StateAutoQuietEntry(BaseModel):
    ts: float
    rms_avg_at_trigger: float
    duration_s: float
    classification: str


class _StateRoverCharge(BaseModel):
    state: str
    locked: bool
    message: str


class StateResponse(BaseModel):
    """M49.4 — aggregated live system state."""

    ts: str
    subconscious: _StateSubconscious | None
    conscious: _StateConscious | None
    guardian: _StateGuardian | None
    mood: _StateMood | None
    queue: _StateQueue | None
    quiet_mode: _StateQuiet | None
    intro_pool_mode: str | None
    current_persona: _StatePersona | None
    current_voice_engine: str | None
    current_model_id: str | None
    ambient_noise: _StateAmbientNoise | None
    auto_quiet_history: list[_StateAutoQuietEntry]
    conv_backend: _StateConvBackend | None
    transcript: list[_StateTranscriptEvent]
    audio: dict | None
    processing_scope: str | None
    processing_plan: dict | None
    think_cue: dict | None
    voice_path: str | None
    rover_charge: _StateRoverCharge | None = None


class TranscriptResponse(BaseModel):
    """Shape of GET /transcript."""

    model_id: str | None
    count: int
    events: list[_StateTranscriptEvent]


_ERR_400 = {"model": ErrorResponse, "description": "Bad request (validation or shape error)."}
_ERR_403 = {"model": ErrorResponse, "description": "Forbidden (policy refused; not an auth failure)."}
_ERR_404 = {"model": ErrorResponse, "description": "Resource not found."}
_ERR_409 = {"model": ErrorResponse, "description": "State conflict."}

"""M20 — HA-compatible notification API.

External services (Home Assistant, push receivers, custom rest_command,
manual curl) POST a notification to our endpoint. The robot either
announces it immediately (if idle) or queues it.

Schema mirrors HA's notify.notify shape — `{message, title?, data?}` —
so HA's built-in `rest` notification platform can target us with zero
custom payload transformation. Our optional fields:
  - urgency: "low" | "medium" | "high" | "critical" (LLM-classified
              if absent)
  - source:  string identifier for debugging
  - data.classified: pre-computed classification dict (skips the LLM)

A notification is "received" when it lands on the queue. It's
"announced" when the subconscious draws it out, classifies (if needed),
generates a MotionDesire, and TTS-speaks the announcement.

----------------------------------------------------------------------
M52 refactor (PURE re-org, ZERO behaviour change)
----------------------------------------------------------------------
This used to be a single ~2500-line module. It is now a package split by
cohesive domain:

  * models.py    — pydantic request/response schemas, the QueuedNotification
                   dataclass, the urgency/intent/prosody/mood Literals, the
                   intent→mood map, the M21 re-announce cap + backoff.
  * nqueue.py    — JSONL NotificationQueue + the env-aware singleton picker
                   (default_queue / _reset_default_queue_for_testing).
  * quiet.py     — M20.8 quiet-mode (+ the critical-bypass predicate).
  * silent.py    — M21.5 silent-signaling + conv-thread pre-prompt +
                   the LLM-unavailable fallback_classification.
  * llm.py       — classify / batch-summarise / interpret + their toggles.
  * intros.py    — M20.7/M20.10/M20.13 intro + content-animation gestures
                   + the source / voice helpers.
  * coalesce.py  — M21 coalesce / content-hash / log-throttle state.
  * snooze.py    — M21 per-id snooze list.
  * drainer.py   — M20.6 drainer + the desire builders.

This __init__ RE-EXPORTS the complete public surface so every existing
`from reachy_subconscious_expression_app.notifications import X` and
`reachy_subconscious_expression_app.notifications.X` keeps working
byte-identically. Names that other code (or the tests) monkeypatch on this
package — the three LLM functions, `_DEFAULT_QUEUE`, `_COALESCE_STATE`, and
the `*_FILE` path constants — are resolved through this package object at
call time inside the submodules, so a `monkeypatch.setattr(notif_mod, ...)`
is observed exactly as it was when everything lived in one module.
"""

from __future__ import annotations

# ---- compatibility: incidental top-level bindings the monolith exposed ---
# The pre-M52 single module imported these at module scope, so they were
# (incidentally) reachable as `notifications.<name>`. Nothing in-tree relies
# on that, but we re-bind them here so the importable surface stays exactly
# byte-identical and any out-of-tree `notifications.json` / `.time` / etc.
# keeps resolving.
import hashlib  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import os  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from dataclasses import asdict, dataclass, field  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import Literal  # noqa: F401
from uuid import uuid4  # noqa: F401

from pydantic import BaseModel, ConfigDict, Field  # noqa: F401

from ..core.state_paths import persistent_path as _persistent_path  # noqa: F401

# ---- models + shared constants -------------------------------------------
from .models import (
    log,
    MAX_REANNOUNCE_COUNT,
    _REANNOUNCE_BACKOFF_S,
    _next_reannounce_delay,
    Urgency,
    NotifyIntent,
    Prosody,
    NotificationRequest,
    MoodCategory,
    INTENT_TO_MOOD,
    _mood_for_intent,
    NotificationClassification,
    QuietRequest,
    BatchSummaryLLMRequest,
    IntroPoolMode,
    IntroPoolModeRequest,
    SnoozeRequest,
    QueuedNotification,
    BatchSummary,
    InterpretModeRequest,
    InterpretedNotification,
)

# ---- queue + singleton picker --------------------------------------------
from .nqueue import (
    DEFAULT_QUEUE_PATH,
    NotificationQueue,
    _DEFAULT_QUEUE,
    default_queue,
    _reset_default_queue_for_testing,
)

# ---- LLM classifier + toggles --------------------------------------------
from .llm import (
    classify_notification,
    BATCH_SUMMARY_LLM_FILE,
    DEFAULT_BATCH_SUMMARY_LLM_ON,
    _batch_summary_llm_file,
    batch_summary_llm_active,
    set_batch_summary_llm,
    clear_batch_summary_llm,
    summarise_batch_with_llm,
    INTERPRET_MODE_FILE,
    DEFAULT_INTERPRET_MODE_ON,
    _interpret_mode_file,
    interpret_mode_active,
    set_interpret_mode,
    clear_interpret_mode,
    interpret_notification_with_llm,
)

# ---- silent-signaling + pre-prompt + fallback ----------------------------
from .silent import (
    SILENT_URGENCIES,
    URGENT_URGENCIES,
    should_signal_silently,
    is_urgent,
    queued_is_urgent,
    peek_has_urgent,
    primitive_for_silent_signal,
    PRE_PROMPT_FILE,
    append_pre_prompt_entry,
    consume_pre_prompt,
    format_pre_prompt_block,
    fallback_classification,
)

# ---- quiet mode ----------------------------------------------------------
from .quiet import (
    QUIET_FILE,
    DEFAULT_QUIET_WINDOW_S,
    _quiet_file,
    quiet_mode_until,
    quiet_mode_active,
    set_quiet_window,
    clear_quiet_mode,
    _is_critical,
)

# ---- intro / content-animation gestures + source/voice helpers -----------
from .intros import (
    INTRO_FALLBACK_PRIMITIVE,
    INTRO_FIXED_PRIMITIVE,
    INTRO_ATTENTION_POOL,
    INTRO_POOL_MODE_FILE,
    INTRO_POOL_MODES,
    DEFAULT_INTRO_POOL_MODE,
    _intro_pool_mode_file,
    intro_pool_mode_active,
    set_intro_pool_mode,
    clear_intro_pool_mode,
    _source_prefix,
    _pick_intro_primitive,
    NOTIFY_CLOSER_POOL,
    NOTIFY_CLOSER_POOL_CRITICAL,
    NOTIFY_CLOSER_FALLBACK,
    _notify_anim_off,
    _notify_anim_max_stages,
    _pick_closer_primitive,
    _build_content_primitive_sequence,
    _reroll_opener_excluding,
    _REMOTE_SOURCE_PREFIXES,
    _INTERNAL_SOURCES,
    _is_remote_source,
    _intro_label,
    _resolve_intro_flag,
    _validate_piper_voice,
)

# ---- coalesce / dedupe / log-throttle ------------------------------------
from .coalesce import (
    COALESCE_STATE_FILE,
    _COALESCE_PRUNE_MAX_AGE_S,
    _coalesce_state_file,
    _str_key,
    _load_persisted_coalesce,
    _save_persisted_coalesce,
    _COALESCE_STATE,
    CONTENT_HASH_OBSERVE_WINDOW_S,
    _CONTENT_HASH_STATE,
    _content_hash,
    _normalize_source,
    _normalize_message,
    _hash_key,
    _LOG_THROTTLE_WINDOW_S,
    _COALESCE_LOG_STATE,
    _should_log_coalesce_skip,
)

# ---- per-id snooze list --------------------------------------------------
from .snooze import (
    NOTIFY_SNOOZE_FILE,
    DEFAULT_SNOOZE_S,
    DEFAULT_SNOOZE_ALL_S,
    _snooze_file,
    _load_snooze_map,
    _save_snooze_map,
    snoozed_ids,
    snooze_notification,
    snooze_all_pending,
    clear_snooze,
)

# ---- drainer + desire builders -------------------------------------------
from .drainer import (
    _NOTIFY_TO_DESIRE_INTENT,
    drain_notifications_to_desires,
    DEFAULT_CONTENT_ENGINE,
    BATCH_SUMMARY_MAX_ITEMS,
    _URGENCY_RANK,
    BATCH_URGENCY_TO_MOOD,
    _dominant_urgency,
    _build_batch_summary_desire,
    _build_desire_from_notification,
)

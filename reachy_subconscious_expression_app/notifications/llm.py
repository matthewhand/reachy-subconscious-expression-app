"""LLM-backed notification helpers (classify / batch-summarise / interpret)
plus their file-backed feature toggles.

Split out of the M20 god-module (M52 refactor) — PURE re-org, no behaviour
change.

  * M20.9 — LLM-summarised batch toggle (`BATCH_SUMMARY_LLM_FILE`).
  * M20.12 — per-notification LLM brief mode (`INTERPRET_MODE_FILE`).

Both toggle files default ON; "1"/"0" content toggles explicitly so the
subconscious (a separate process from the WebUI) can read the WebUI's toggle
without IPC. The `_xxx_file()` indirections read the constants back through
the package object so `monkeypatch.setattr(notif_mod, "<FILE>", p)` works.
"""

from __future__ import annotations

import os
from pathlib import Path

from .intros import _intro_label
from .models import (
    BatchSummary,
    InterpretedNotification,
    NotificationClassification,
    NotificationRequest,
    _mood_for_intent,
    effective_urgency,
    log,
)
from ..core.state_paths import persistent_path as _persistent_path
from ..llm import health as _llm_health


def _pkg():
    """Lazy package handle so `monkeypatch.setattr(notif_mod, "<FILE>", p)`
    is observed by the `_xxx_file()` indirections at call time."""
    import reachy_subconscious_expression_app.notifications as _n
    return _n


# ---- LLM classifier ------------------------------------------------------


def _openai_compat_endpoint() -> "tuple[str, str, str] | None":
    """Return ``(base_url, api_key, default_model)`` for an OpenAI-compatible
    analysis endpoint (e.g. a local/LiteLLM proxy) when configured via
    ``OPENAI_BASE_URL`` (or ``OPENAI_API_BASE``) + ``OPENAI_API_KEY``, else None.

    Reads the live ``~/reachy-boot/.env`` as a fallback to the process env, so a
    key added from the dashboard takes effect without a service restart. The
    model defaults to ``REACHY_EXPRESS_LLM_MODEL`` or ``large``."""
    import os

    def _get(k: str) -> str:
        v = os.environ.get(k)
        if v:
            return v
        try:
            from ..core.credentials import read_env_file
            return read_env_file().get(k, "") or ""
        except Exception:  # noqa: BLE001
            return ""

    base = _get("OPENAI_BASE_URL") or _get("OPENAI_API_BASE")
    key = _get("OPENAI_API_KEY")
    if not (base and key):
        return None
    return base, key, (_get("REACHY_EXPRESS_LLM_MODEL") or "large")


@_llm_health.tracked("classify")
def classify_notification(req: NotificationRequest, *,
                          model: str | None = None) -> NotificationClassification | None:
    """Use the expression LLM (gemma-4-26B-A4B-it by default, audited 6/6
    on this task 2026-05-16) to fill in urgency + intent + a spoken
    announcement. Returns None on failure; caller should fall back to a
    sensible default (e.g. urgency="medium", intent="inform").

    The endpoint can also accept a pre-classified payload in
    `data.classified`; that path bypasses the LLM entirely.
    """
    try:
        import instructor
        from openai import OpenAI
    except Exception as e:
        log.warning("classify_notification: missing deps: %s", e)
        return None

    # Prefer an OpenAI-compatible analysis endpoint (local / LiteLLM proxy) when
    # configured; otherwise fall back to the HF router. Either way it's the same
    # OpenAI client + instructor structured-output path below.
    endpoint = _openai_compat_endpoint()
    if endpoint is not None:
        base_url, api_key, default_model = endpoint
    else:
        try:
            from ..llm.llm_models import (
                EXPRESSION_DEFAULT_MODEL_ID, hf_router_base_url, hf_token,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("classify_notification: missing HF deps: %s", e)
            return None
        api_key = hf_token()
        if not api_key:
            log.warning("classify_notification: no analysis LLM configured "
                        "(set OPENAI_BASE_URL+OPENAI_API_KEY, or HF_TOKEN)")
            return None
        base_url, default_model = hf_router_base_url(), EXPRESSION_DEFAULT_MODEL_ID

    chosen_model = model or default_model
    user_msg = req.message
    if req.title:
        user_msg = f"{req.title}: {req.message}"

    try:
        base = OpenAI(api_key=api_key, base_url=base_url, timeout=20.0)
        client = instructor.from_openai(base, mode=instructor.Mode.TOOLS)
        result = client.chat.completions.create(
            model=chosen_model,
            response_model=NotificationClassification,
            messages=[
                {"role": "system",
                 "content":
                    "Classify notifications for a Reachy Mini home robot.\n\n"
                    "spoken_announcement: what the robot says aloud. Be brief "
                    "and natural (≤80 chars). For Slack/chat messages relay them "
                    "as an assistant would: e.g. 'Matt said sweet on Slack.' "
                    "or 'Message from Sarah on Slack: dinner is ready.' "
                    "For home events be direct: 'The dishwasher finished.' "
                    "Never add information not in the input.\n\n"
                    "urgency: For Slack messages from known people default to "
                    "'low' unless the content is clearly urgent (fire, help, "
                    "emergency, question needing immediate reply). Home alerts "
                    "(smoke, water, security) → 'high'. Status/info → 'low'.\n\n"
                    "mood_category: body-language while speaking. Pick ONE of: "
                    "calm, curious, joy, excited, playful, proud, love, sad, "
                    "angry, fearful, bored, shy. Examples — fire/leak → fearful; "
                    "dishwasher done → joy; Slack message → curious; "
                    "idle status → calm."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
        # M20.11 — backfill `mood_category` if the model omitted it.
        if result.mood_category is None:
            result.mood_category = _mood_for_intent(result.intent)
        return result
    except Exception as e:
        log.warning("notification classify failed: %s", e)
        return None


# ---- M20.9 — LLM-summarised batch toggle ---------------------------------
#
# When ON (default), the expiry-batch path feeds the queued non-critical
# notifications to the expression LLM and uses the returned one-sentence
# summary as the spoken `announce_text` for the batch desire. When OFF,
# the rule-based concatenation in `_build_batch_summary_desire` is used.
#
# State lives in a single file (M51: ~/.local/state/reachy/batch-summary-llm;
# env REACHY_BATCH_SUMMARY_LLM_FILE wins). Missing file → default (ON).
# "1"/"0" content toggles explicitly so the subconscious (a separate process
# from the WebUI) can read the WebUI's toggle without IPC. Tests substitute
# the path via the module-level `BATCH_SUMMARY_LLM_FILE`.

BATCH_SUMMARY_LLM_FILE = _persistent_path(
    "REACHY_BATCH_SUMMARY_LLM_FILE", "batch-summary-llm"
)
DEFAULT_BATCH_SUMMARY_LLM_ON = True


def _batch_summary_llm_file() -> Path:
    """Indirection so tests can monkeypatch BATCH_SUMMARY_LLM_FILE."""
    return getattr(_pkg(), "BATCH_SUMMARY_LLM_FILE", BATCH_SUMMARY_LLM_FILE)


def batch_summary_llm_active() -> bool:
    """True if the LLM summariser is enabled.

    Defaults to `DEFAULT_BATCH_SUMMARY_LLM_ON` (True) when the toggle file
    is missing or unreadable. The file contains "1" (on) or "0" (off);
    whitespace and case are tolerated.
    """
    p = _batch_summary_llm_file()
    if not p.exists():
        return DEFAULT_BATCH_SUMMARY_LLM_ON
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_BATCH_SUMMARY_LLM_ON
    if raw == "0":
        return False
    if raw == "1":
        return True
    return DEFAULT_BATCH_SUMMARY_LLM_ON


def set_batch_summary_llm(active: bool) -> None:
    """Write "1" or "0" into the toggle file (creating parents)."""
    p = _batch_summary_llm_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write("1" if active else "0")
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)


def clear_batch_summary_llm() -> bool:
    """Delete the toggle file, reverting to the default. Returns True iff
    a file was actually removed."""
    p = _batch_summary_llm_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


@_llm_health.tracked("batch")
def summarise_batch_with_llm(notifications: list,
                             *, model: str | None = None) -> str | None:
    """M20.9 — feed the queued notifications to the expression LLM and
    return ONE natural-sounding sentence the TTS can speak.

    `notifications` is a list of `QueuedNotification`. We render each as
    `"[urgency] from {label}: {message}"` (label via `_intro_label`) and
    ask `gemma-4-26B-A4B-it` (the same instructor-tools setup as
    `classify_notification`) for a `BatchSummary`.

    Returns the summary string on success, `None` on any failure (missing
    HF token, network error, validation failure, missing deps). Caller is
    expected to fall back to the rule-based concatenation in that case.
    """
    try:
        from ..llm.llm_models import EXPRESSION_DEFAULT_MODEL_ID, hf_router_base_url, hf_token
        import instructor
        from openai import OpenAI
    except Exception as e:
        log.warning("summarise_batch_with_llm: missing deps: %s", e)
        return None

    token = hf_token()
    if not token:
        log.warning("summarise_batch_with_llm: no HF_TOKEN; skipping")
        return None

    if not notifications:
        return None

    # Render the backlog as a numbered list the LLM can chew on.
    lines: list[str] = []
    for i, q in enumerate(notifications, 1):
        try:
            req = NotificationRequest.model_validate(q.request)
        except Exception:
            continue
        label = _intro_label(req)
        raw_cls = getattr(q, "classified", None)
        cls_d = raw_cls if isinstance(raw_cls, dict) else None
        urgency = effective_urgency(req.urgency, (cls_d or {}).get("urgency"))
        msg = (req.message or "").strip()
        lines.append(f"{i}. [{urgency}] from {label}: {msg}")
    if not lines:
        return None
    user_msg = "\n".join(lines)

    chosen_model = model or EXPRESSION_DEFAULT_MODEL_ID
    try:
        base = OpenAI(api_key=token, base_url=hf_router_base_url(), timeout=20.0)
        client = instructor.from_openai(base, mode=instructor.Mode.TOOLS)
        result = client.chat.completions.create(
            model=chosen_model,
            response_model=BatchSummary,
            messages=[
                {"role": "system",
                 "content":
                    "You are summarising a backlog of household notifications "
                    "for a voice assistant. Output ONE sentence, max 25 words, "
                    "that conveys what the listener missed. Group related items. "
                    "Be natural, not robotic. No greetings, no preamble."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
        return result.summary
    except Exception as e:
        log.warning("summarise_batch_with_llm failed: %s", e)
        return None


# ---- M20.12 — per-notification LLM brief mode ----------------------------
#
# When ON (default), every notification's spoken text is run through the
# expression LLM to produce a brief ≤140-char one-sentence rephrase before
# TTS. The interpreted text REPLACES any sender-provided
# `spoken_announcement` so brevity wins over verbosity. Any LLM failure
# (missing HF token, network error, validation, missing deps) silently
# falls back to the existing `spoken_announcement` (or `message` if
# absent) and logs WARN — never silence.
#
# State lives in a single file (M51: ~/.local/state/reachy/interpret-mode;
# env REACHY_INTERPRET_MODE_FILE wins), mirroring the M20.9 batch_summary_llm
# file contract. Missing file → default ON. "1"/"0" content toggles explicitly
# so the subconscious (separate process from the WebUI) can read the WebUI's
# toggle without IPC. Tests substitute the path via the module-level
# `INTERPRET_MODE_FILE`.

INTERPRET_MODE_FILE = _persistent_path(
    "REACHY_INTERPRET_MODE_FILE", "interpret-mode"
)
DEFAULT_INTERPRET_MODE_ON = True


def _interpret_mode_file() -> Path:
    """Indirection so tests can monkeypatch INTERPRET_MODE_FILE."""
    return getattr(_pkg(), "INTERPRET_MODE_FILE", INTERPRET_MODE_FILE)


def interpret_mode_active() -> bool:
    """True if the per-notification LLM brevity rephrase is enabled.

    Defaults to `DEFAULT_INTERPRET_MODE_ON` (True) when the toggle file is
    missing or unreadable. The file contains "1" (on) or "0" (off);
    whitespace and case are tolerated.
    """
    p = _interpret_mode_file()
    if not p.exists():
        return DEFAULT_INTERPRET_MODE_ON
    try:
        raw = p.read_text().strip().lower()
    except Exception:
        return DEFAULT_INTERPRET_MODE_ON
    if raw == "0":
        return False
    if raw == "1":
        return True
    return DEFAULT_INTERPRET_MODE_ON


def set_interpret_mode(active: bool) -> None:
    """Write "1" or "0" into the toggle file (creating parents)."""
    p = _interpret_mode_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write("1" if active else "0")
        _f.flush()
        os.fsync(_f.fileno())
    tmp.replace(p)


def clear_interpret_mode() -> bool:
    """Delete the toggle file, reverting to the default. Returns True iff
    a file was actually removed."""
    p = _interpret_mode_file()
    if not p.exists():
        return False
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


@_llm_health.tracked("interpret")
def interpret_notification_with_llm(
    req: NotificationRequest,
    classified: NotificationClassification | None,
    *, model: str | None = None,
) -> str | None:
    """M20.12 — ask the expression LLM to rephrase a single notification as
    one brief spoken sentence (≤140 chars).

    Inputs: `message + title + source + urgency + intent` (classified.intent
    when available). Output: the brief `text` string, or `None` on any
    failure (missing HF token, network, validation, missing deps). Caller
    is expected to fall back to `classified.spoken_announcement` (or
    `req.message`) in that case.
    """
    try:
        from ..llm.llm_models import EXPRESSION_DEFAULT_MODEL_ID, hf_router_base_url, hf_token
        import instructor
        from openai import OpenAI
    except Exception as e:
        log.warning("interpret_notification_with_llm: missing deps: %s", e)
        return None

    token = hf_token()
    if not token:
        log.warning("interpret_notification_with_llm: no HF_TOKEN; skipping")
        return None

    intent = (classified.intent if classified else None) or "unknown"
    urgency = effective_urgency(
        req.urgency,
        classified.urgency if classified else None,
    )
    title = (req.title or "(none)").strip() or "(none)"
    message = (req.message or "").strip()
    source = req.source or "(unknown)"

    user_msg = (
        f"Source: {source}\n"
        f"Urgency: {urgency}\n"
        f"Intent: {intent}\n"
        f"Title: {title}\n"
        f"Message: {message}\n"
    )

    chosen_model = model or EXPRESSION_DEFAULT_MODEL_ID
    try:
        base = OpenAI(api_key=token, base_url=hf_router_base_url(), timeout=20.0)
        client = instructor.from_openai(base, mode=instructor.Mode.TOOLS)
        result = client.chat.completions.create(
            model=chosen_model,
            response_model=InterpretedNotification,
            messages=[
                {"role": "system",
                 "content":
                    "Rewrite the notification as ONE brief spoken sentence "
                    "(≤140 chars). Keep the key information; drop CLI / "
                    "technical noise; use natural spoken English. Do NOT "
                    "add information that is not in the input. No greetings, "
                    "no preamble."},
                {"role": "user", "content": user_msg},
            ],
            max_retries=2,
        )
        return result.text.strip()
    except Exception as e:
        log.warning("interpret_notification_with_llm failed: %s", e)
        return None

"""Expression LLM — gated ambient-motion generator.

Lives inside the subconscious. Runs ONLY when:
  - state ∈ {SPEAKING, THINKING}
  - last_desire_age > T_quiet (so explicit desires aren't shadowed)
  - last_expression_call_age > T_throttle (rate limit)

Reads the express prompt + recent chat history; asks a (cheap, on-device or
HF deployed) LLM to emit a MotionPlan-shaped JSON; converts that to a
MotionDesire and enqueues it as `source="ambient"`.

The actual LLM call is pluggable so we can run tests + start with a no-op
in M9 v1. M9 v2 wires a real HF Inference call.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from ..core.ephemeral_paths import path_for
from ..core.queue import DesiresQueue
from ..core.schema import MotionDesire
from ..llm import health as _llm_health
from .state_machine import State, StateMachine

log = logging.getLogger("expression-llm")


T_QUIET_S = float(os.environ.get("EXPRESS_T_QUIET", "1.5"))
T_THROTTLE_S = float(os.environ.get("EXPRESS_T_THROTTLE", "2.0"))
# Maximum pending desires in the queue before the express LLM stops adding
# more.  When the executor falls behind (motor latency, busy signal), we skip
# the enqueue so LLM cost doesn't grow with the backlog.
MAX_QUEUE_DEPTH = int(os.environ.get("EXPRESS_MAX_QUEUE_DEPTH", "3"))


def express_max_retries() -> int:
    """Issue #61 — total retries for one expression call, capped at 1.

    ``EXPRESS_LLM_MAX_RETRIES`` (default 1, clamped to 0..1) is applied to the
    OpenAI transport (timeouts / connection errors); instructor gets a single
    attempt, so one call costs at most two HTTP requests. Previously the SDK
    default (2 transport retries) multiplied with instructor's 2 attempts."""
    try:
        v = int(float(os.environ.get("EXPRESS_LLM_MAX_RETRIES", "1") or 1))
    except ValueError:
        v = 1
    return max(0, min(1, v))
CHAT_HISTORY_FILE = path_for("chat_history")


# Type of the LLM callable. Takes (history, prompt) and returns a parsed
# MotionDesire or None. M9 v1 provides a no-op default; M9 v2 plugs in HF.
LLMCallable = Callable[[list[dict], str], Optional[MotionDesire]]


def noop_llm(history: list[dict], prompt: str) -> Optional[MotionDesire]:
    """Default LLM stub — never emits anything. Replace via dep injection."""
    return None


def _non_cloud_expression(history: list[dict], prompt: str):
    """LAN/device expression call, or None. Never falls through to cloud."""
    from ..core.processing_scope import (
        current,
        expression_call_allowed,
        expression_target,
        model_allowed_for_scope,
    )
    if current() == "cloud":
        return _CLOUD_EXPRESSION
    if not expression_call_allowed():
        log.info("expression LLM skipped (device chat in flight)")
        return None
    target = expression_target()
    if target is None:
        log.info("expression LLM skipped (processing_scope)")
        return None
    try:
        if not model_allowed_for_scope(getattr(target, "model", None)):
            log.error(
                "expression LLM refuse model=%s dest=%s scope=%s",
                getattr(target, "model", None),
                getattr(target, "destination", None),
                current(),
            )
            return None
    except Exception:
        log.exception("expression LLM scope-model check failed; fail-closed")
        return None
    return openai_compat_expression(history, prompt, target)


_CLOUD_EXPRESSION = object()


def openai_compat_expression(
    history: list[dict],
    prompt: str,
    target,
) -> Optional[MotionDesire]:
    """Chat-completions call against a LAN or on-device OpenAI-compatible URL."""
    try:
        import httpx
    except Exception as e:
        log.warning("httpx not importable: %s", e)
        return None
    messages: list[dict] = [{"role": "system", "content": prompt}]
    for h in history[-10:]:
        role = h.get("role", "user")
        content = h.get("content", "")
        if role and content:
            messages.append({"role": role, "content": str(content)[:500]})
    headers = {"Content-Type": "application/json"}
    try:
        from ..core.processing_scope import expression_call_allowed
    except Exception:
        return None
    # Gate outside the key lookup's except: a failure there must not skip it.
    if not expression_call_allowed():
        return None
    try:
        from ..core.processing_scope import key_for_url
        key = key_for_url(getattr(target, "url", None), "")
        if key:
            headers["Authorization"] = f"Bearer {key}"
    except Exception:
        pass
    body = {
        "model": target.model,
        "messages": messages,
        "max_tokens": 128,
        "temperature": 0.7,
    }
    try:
        from ..core.processing_scope import no_think_fields
        body.update(no_think_fields(getattr(target, "destination", None)))
    except Exception:
        pass
    try:
        resp = httpx.post(target.url, headers=headers, json=body, timeout=8.0)
        resp.raise_for_status()
        payload = resp.json()["choices"][0]["message"]["content"] or ""
    except Exception as e:
        log.warning("scoped expression LLM failed: %s", e)
        return None
    return parse_llm_json_to_desire(payload)


def hf_llm(
    history: list[dict],
    prompt: str,
    *,
    model: str | None = None,
    timeout_s: float = 8.0,
) -> Optional[MotionDesire]:
    """Real LLM call against Hugging Face Inference.

    Uses huggingface_hub.InferenceClient with the project's HF_TOKEN (if any).
    Picks a small chat-capable model by default; override via EXPRESS_HF_MODEL.

    Returns None on any failure (network, parse, validation) — caller swallows.
    """
    try:
        scoped = _non_cloud_expression(history, prompt)
    except Exception:
        log.exception("expression LLM scope check failed; fail-closed")
        try:
            from ..core.processing_scope import current
            if current() != "cloud":
                return None
        except Exception:
            return None
        scoped = _CLOUD_EXPRESSION
    if scoped is not _CLOUD_EXPRESSION:
        return scoped
    try:
        from huggingface_hub import InferenceClient
    except Exception as e:
        log.warning("huggingface_hub not importable: %s", e)
        return None

    # Align with the curated expression default (see llm_models.py). The
    # instructor backend uses the same source-of-truth; keeping hf_llm on
    # its own hardcoded model meant `EXPRESS_LLM_MODE=hf` silently picked
    # a different (smaller, older) model than `EXPRESS_LLM_MODE=instructor`.
    from ..llm import llm_models
    model = (
        model
        or os.environ.get("EXPRESS_HF_MODEL")
        or llm_models.EXPRESSION_DEFAULT_MODEL_ID
    )
    token = os.environ.get("HF_TOKEN") or None

    # Build a chat-completion call. Recent history as messages; the express
    # prompt as the system role.
    messages: list[dict] = [{"role": "system", "content": prompt}]
    for h in history[-10:]:
        role = h.get("role", "user")
        content = h.get("content", "")
        if role and content:
            messages.append({"role": role, "content": str(content)[:500]})

    try:
        client = InferenceClient(model=model, token=token, timeout=timeout_s)
        rsp = client.chat_completion(messages=messages, max_tokens=128, temperature=0.7)
    except Exception as e:
        from ..conversation.llm_circuit import note_http_error_from_exc
        note_http_error_from_exc(e)
        log.warning("HF inference failed: %s", e)
        return None

    try:
        payload = rsp.choices[0].message.content or ""
    except Exception as e:
        log.warning("HF response shape unexpected: %s", e)
        return None

    return parse_llm_json_to_desire(payload)


def _call_instructor_hf(
    messages: list[dict],
    prompt: str = "",
    history: list[dict] | None = None,
    model: str | None = None,
    timeout_s: float = 8.0,
) -> Optional[MotionDesire]:
    """Call the analysis client to produce a structured MotionDesire.

    Uses `llm_models.analysis_client(model=model, timeout_s=timeout_s)`.
    Catches all exceptions, logs a warning, and returns None cleanly.
    """
    try:
        scoped = _non_cloud_expression(history or [], prompt)
    except Exception:
        log.exception("expression LLM scope check failed; fail-closed")
        try:
            from ..core.processing_scope import current
            if current() != "cloud":
                return None
        except Exception:
            return None
        scoped = _CLOUD_EXPRESSION
    if scoped is not _CLOUD_EXPRESSION:
        return scoped
    from ..llm import llm_models
    try:
        client, chosen_model = llm_models.analysis_client(
            model=model, timeout_s=timeout_s, max_retries=express_max_retries())
        return client.chat.completions.create(
            model=chosen_model,
            response_model=MotionDesire,
            messages=messages,
            max_retries=1,   # instructor: total attempts (1 = no re-ask)
        )
    except Exception as e:
        from ..conversation.llm_circuit import note_http_error_from_exc
        note_http_error_from_exc(e)
        log.warning("instructor/HF call failed: %s", e)
        return None


@_llm_health.tracked("expression")
def instructor_llm(
    history: list[dict],
    prompt: str,
    *,
    model: str | None = None,
    timeout_s: float = 8.0,
) -> Optional[MotionDesire]:
    """LLM call with **guaranteed structured output** via `instructor`.

    Wraps an OpenAI-compatible client (pointed at local LiteLLM or HF router)
    and uses instructor to force the model to emit a valid MotionDesire —
    no JSON parsing on our side, no recovery dance.

    Returns None on any failure (network, validation) — caller swallows.
    """
    try:
        scoped = _non_cloud_expression(history, prompt)
    except Exception:
        log.exception("expression LLM scope check failed; fail-closed")
        try:
            from ..core.processing_scope import current
            if current() != "cloud":
                return None
        except Exception:
            return None
        scoped = _CLOUD_EXPRESSION
    if scoped is not _CLOUD_EXPRESSION:
        return scoped
    # Constrain the model to the actual primitive registry: pass the valid
    # names in the system prompt so the model doesn't invent (celebrate1,
    # warm1, gentle1 etc. that don't exist).
    try:
        from ..expression.primitives import default_registry
        valid_prims = sorted(default_registry().all().keys())
        vocab_addendum = (
            "\n\nWhen filling `primitives`, choose ONLY from this list of "
            f"valid primitive names; do not invent new names. Valid names "
            f"({len(valid_prims)} total): {', '.join(valid_prims)}."
        )
        prompt = prompt + vocab_addendum
    except Exception:
        # Registry not loadable in test env — skip vocabulary constraint.
        pass

    messages: list[dict] = [{"role": "system", "content": prompt}]
    for h in history[-10:]:
        role = h.get("role", "user")
        content = h.get("content", "")
        if role and content:
            messages.append({"role": role, "content": str(content)[:500]})

    desire = _call_instructor_hf(
        messages=messages,
        prompt=prompt,
        history=history,
        model=model,
        timeout_s=timeout_s,
    )
    if desire is None:
        return None

    # Drop any primitive names the model invented despite the prompt.
    try:
        from ..expression.primitives import default_registry
        valid = set(default_registry().all().keys())
        bad = [p for p in (desire.primitives or []) if p not in valid]
        if bad:
            log.warning("dropping invented primitives %r (not in registry)", bad)
            desire = desire.model_copy(update={
                "primitives": [p for p in desire.primitives if p in valid],
            })
    except Exception:
        pass

    try:
        return desire.model_copy(update={"source": "ambient"})
    except Exception:
        return desire


_RECOGNIZED_LLM_MODES = ("instructor", "hf", "noop")


def make_default_llm() -> LLMCallable:
    """Resolve the production LLM based on env. Falls back to no-op."""
    raw_mode = os.environ.get("EXPRESS_LLM_MODE")
    mode = (raw_mode or "noop").lower()
    if mode == "instructor":
        log.info("expression-llm: using instructor + HF router backend")
        return instructor_llm
    if mode == "hf":
        log.info("expression-llm: using legacy HF inference backend")
        return hf_llm
    if mode == "noop" and (raw_mode is None or raw_mode == ""):
        # Unset → expected default for fresh installs / tests.
        log.info("expression-llm: using noop backend (set EXPRESS_LLM_MODE=instructor to enable)")
        return noop_llm
    if mode == "noop":
        # Explicit opt-in to noop — still INFO, the operator meant it.
        log.info("expression-llm: using noop backend (EXPRESS_LLM_MODE=noop)")
        return noop_llm
    # Set to something we don't recognise — almost certainly a typo
    # (e.g. EXPRESS_LLM_MODE=instuctor). Make it loud so it doesn't
    # silently degrade in prod.
    log.warning(
        "expression-llm: EXPRESS_LLM_MODE=%r is not recognised; "
        "falling back to noop backend. Recognised values: %s",
        raw_mode, ", ".join(_RECOGNIZED_LLM_MODES),
    )
    return noop_llm


def parse_llm_json_to_desire(payload: str) -> Optional[MotionDesire]:
    """Parse the LLM's JSON response into a MotionDesire.

    The express prompt enforces JSON-only output matching the desire schema.
    Returns None on any parse/validation failure (logged at WARN).
    """
    try:
        data = json.loads(payload.strip())
    except json.JSONDecodeError as e:
        log.warning("express LLM returned non-JSON: %s", e)
        return None
    if not isinstance(data, dict):
        # Valid JSON but not an object (e.g. "[]", "null", a bare string) — the
        # setdefault below would raise AttributeError, escaping the documented
        # "returns None on any parse/validation failure" contract (and a caller
        # outside step()'s guard, e.g. hf_llm mode, would propagate it).
        log.warning("express LLM returned non-object JSON (%s)",
                    type(data).__name__)
        return None
    # The schema needs source="ambient" — patch it in if the LLM omitted.
    data.setdefault("source", "ambient")
    try:
        return MotionDesire.model_validate(data)
    except Exception as e:
        log.warning("express LLM payload failed schema: %s", e)
        return None


def load_history(limit: int = 50) -> list[dict]:
    """Read tail of the chat history JSON-line file. Empty if no file."""
    if not CHAT_HISTORY_FILE.exists():
        return []
    try:
        lines = CHAT_HISTORY_FILE.read_text().splitlines()[-limit:]
    except Exception:
        return []
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def load_express_prompt() -> str:
    """Read the express prompt from the WebUI's data dir."""
    p = (
        Path(__file__).resolve().parent.parent
        / "webui" / "data" / "prompts" / "express_default.txt"
    )
    if not p.exists():
        return "Output one motion-desire JSON for the recent chat. Calm if quiet."
    return p.read_text()


def _current_express_model() -> str:
    """The model id the express backends resolve to — the same precedence
    ``hf_llm``/``instructor_llm`` use (env ``EXPRESS_HF_MODEL`` then the
    curated expression default). Used only to label transcript events."""
    from ..llm import llm_models
    try:
        return llm_models.analysis_endpoint()["model"]
    except Exception:
        return os.environ.get("EXPRESS_HF_MODEL") or llm_models.EXPRESSION_DEFAULT_MODEL_ID


def _barge_storm_active() -> bool:
    try:
        from ..core import barge_signal
        return barge_signal.storm_active()
    except Exception:
        return False


def _barge_cancel_gen() -> int:
    try:
        from ..core import barge_signal
        return barge_signal.cancel_generation()
    except Exception:
        return 0


class ExpressionLLM:
    """Periodic gated runner. Owns its own timer thread."""

    POLL_INTERVAL_S = 0.5

    def __init__(
        self,
        state: StateMachine,
        queue: DesiresQueue,
        llm: LLMCallable | None = None,
        t_quiet_s: float = T_QUIET_S,
        t_throttle_s: float = T_THROTTLE_S,
        *,
        engaged_fn: Callable[[], bool] | None = None,
        word_threshold: int = 0,
        anim_gate_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.state = state
        self.queue = queue
        self.llm: LLMCallable = llm or noop_llm
        self.t_quiet_s = t_quiet_s
        self.t_throttle_s = t_throttle_s
        # M78 — folded model: the guardian/subconscious state machine never
        # actually enters SPEAKING/THINKING (nothing drives those edges), so the
        # default state gate would never open in-process. ``engaged_fn`` lets the
        # caller substitute a different "is a conversation live right now?" signal
        # (we wire the M62 conversation-activity heartbeat). None preserves the
        # historical SPEAKING/THINKING gate (standalone + existing tests).
        self.engaged_fn = engaged_fn
        # Engaged + tracker-lock gate (anim handoff). None = no extra close.
        self.anim_gate_fn = anim_gate_fn
        # M78 — content-driven cadence: instead of a wall-clock throttle, fire one
        # ambient expression per ``word_threshold`` words of NEW transcript, so
        # HF cost tracks how much was actually said (nothing while quiet). 0
        # disables it (time-throttle only) — the historical behaviour + tests.
        self.word_threshold = word_threshold
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_call_ts: float = 0.0
        self._last_enqueue_ts: float = 0.0  # tracked separately for the quiet gate
        # Monotonic cumulative count of transcript words seen, and the value it
        # held at the last expression call — their difference is "new words since
        # we last expressed". Tracked by line cursor so it survives file capping
        # within a session and rebaselines cleanly when a new session clears it.
        self._cum_words: int = 0
        self._lines_consumed: int = 0
        self._words_at_last_call: int = 0
        self._last_storm_log_ts: float = 0.0

    # ---- public lifecycle ------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        # Seed the word baseline to whatever transcript already exists so a
        # backlog from a prior session can't trigger an immediate burst — only
        # words spoken AFTER we start count toward the first expression.
        try:
            self._words_at_last_call = self._refresh_word_count()
        except Exception:
            log.debug("word-count seed failed (non-fatal)", exc_info=True)
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="expression-llm", daemon=True,
        )
        self._thread.start()
        log.info("expression-llm started (T_quiet=%.1f T_throttle=%.1f)",
                 self.t_quiet_s, self.t_throttle_s)

    def stop(self, timeout: float = 2.0) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            # Likely blocked in an in-flight LLM call (its timeout can exceed
            # this join). Daemon thread, so it won't block exit — but log it so
            # a leaked worker is observable (e.g. across a guardian respawn).
            log.warning("expression-llm thread did not stop within %.1fs "
                        "(LLM call in flight?)", timeout)
        self._thread = None

    # ---- gating + invocation ---------------------------------------------

    def _refresh_word_count(self) -> int:
        """Update + return the monotonic cumulative transcript word count.

        Adds the words of any transcript lines appended since the last read.
        Append-only within a conversation session (the transcript tap clears the
        file when a new session starts), so a line cursor is sufficient; if the
        file is shorter than last time (a new session cleared it), the cursor
        resets to 0 and the fresh session's words start counting from there.
        Never raises — a read hiccup just returns the prior count.
        """
        try:
            if not CHAT_HISTORY_FILE.exists():
                self._lines_consumed = 0
                return self._cum_words
            lines = CHAT_HISTORY_FILE.read_text().splitlines()
        except Exception:
            return self._cum_words
        if len(lines) < self._lines_consumed:
            self._lines_consumed = 0  # file rotated/cleared — new session
        for line in lines[self._lines_consumed:]:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("role") in ("user", "assistant"):
                self._cum_words += len(str(rec.get("content", "")).split())
        self._lines_consumed = len(lines)
        return self._cum_words

    def is_gated_open(self, now: float | None = None) -> bool:
        """All gating predicates from DESIGN.md M9 (+ M78). Used in tests."""
        now = now or time.monotonic()
        # Engagement gate: a live conversation. Default = the historical
        # SPEAKING/THINKING state check; folded model injects a heartbeat probe.
        if self.engaged_fn is not None:
            try:
                if not self.engaged_fn():
                    return False
            except Exception:
                log.debug("engaged_fn raised; gating closed", exc_info=True)
                return False
        elif self.state.current not in (State.SPEAKING, State.THINKING):
            return False
        if self.anim_gate_fn is not None:
            try:
                if not self.anim_gate_fn():
                    return False
            except Exception:
                log.debug("anim_gate_fn raised; gating closed", exc_info=True)
                return False
        if now - self._last_call_ts < self.t_throttle_s:
            return False
        if now - self._last_enqueue_ts < self.t_quiet_s:
            return False
        # Content gate (M78): require enough NEW transcript since the last call.
        if self.word_threshold > 0:
            new_words = self._refresh_word_count() - self._words_at_last_call
            if new_words < self.word_threshold:
                return False
        # Queue-depth gate: if the executor is backed up, skip this LLM call
        # rather than wasting tokens on desires that would sit unplayed.
        if MAX_QUEUE_DEPTH > 0 and self.queue.depth() >= MAX_QUEUE_DEPTH:
            return False
        return True

    def note_explicit_desire_enqueued(self) -> None:
        """Called when an explicit (tool_call) desire was just enqueued —
        push the quiet timer so the express LLM doesn't shadow it."""
        self._last_enqueue_ts = time.monotonic()

    def step(self) -> Optional[MotionDesire]:
        """One iteration. Returns the desire it enqueued (or None)."""
        try:
            from ..conversation.llm_circuit import get_expression_circuit
            if get_expression_circuit().is_open():
                return None
        except Exception:
            pass
        if not self.is_gated_open():
            return None
        try:
            from ..core.processing_scope import expression_call_allowed
            if not expression_call_allowed():
                return None
        except Exception:
            pass
        self._last_call_ts = time.monotonic()
        # Consume the word budget: the next expression needs another
        # word_threshold words of fresh transcript, whatever the LLM returns.
        self._words_at_last_call = self._cum_words
        # Issue #61 — an interruption storm (e.g. a TV talking over the chat)
        # makes every expression stale before it lands: skip the call.
        if _barge_storm_active():
            now = time.monotonic()
            if now - self._last_storm_log_ts > 10.0:
                self._last_storm_log_ts = now
                log.info("expression-llm: skipping calls during an interruption storm")
            return None
        gen0 = _barge_cancel_gen()
        history = load_history()
        prompt = load_express_prompt()
        t0 = time.monotonic()
        try:
            desire = self.llm(history, prompt)
        except Exception:
            log.exception("LLM callable raised; skipping this iteration")
            return None
        latency_s = time.monotonic() - t0
        if desire is None:
            return None
        # Issue #61 — the turn this call reacted to was cancelled while the
        # (uncancellable, synchronous) call was in flight: drop the result.
        if _barge_cancel_gen() != gen0:
            log.info("expression-llm: discarding result — the conversation turn "
                     "was cancelled mid-call (%.1fs)", latency_s)
            return None
        # M60 follow-through — publish the heard line + this categorisation to
        # the M59 transcript ring (the conv introspection tool and the WebUI
        # transcript feed read it). Best-effort: NEVER blocks the express loop.
        self._publish_transcript_event(history, desire, latency_s)
        # Force the source so the executor knows this was ambient.
        try:
            desire = desire.model_copy(update={"source": "ambient"})
        except Exception:
            pass
        self.queue.enqueue(desire)
        self._last_enqueue_ts = time.monotonic()
        return desire

    def _publish_transcript_event(
        self, history: list[dict], desire: MotionDesire, latency_s: float,
    ) -> None:
        """Best-effort: append the newest heard user line + the LLM's
        categorisation to the M59 transcript ring (``live_contracts``), so the
        M60 ``describe_current_expression`` tool and the WebUI transcript feed
        see what the express LLM made of the conversation. Mirrors the field
        mapping of the legacy ``bin/transcript_to_motion.py`` bridge (the only
        prior writer, dead in folded production). Swallows ALL failures —
        publishing telemetry must never block or crash the express loop.
        """
        try:
            from ..core import live_contracts

            text = ""
            for rec in reversed(history):
                if isinstance(rec, dict) and rec.get("role") == "user":
                    text = str(rec.get("content", ""))
                    break
            live_contracts.append_transcript_event(
                text=text,
                role="user",
                intent=getattr(desire, "intent", None),
                primitives=getattr(desire, "primitives", None),
                intensity=getattr(desire, "intensity", None),
                announce_text=getattr(desire, "announce_text", None),
                model=_current_express_model(),
                latency_s=round(latency_s, 3),
            )
        except Exception:
            log.debug("transcript event publish failed (non-fatal)", exc_info=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:
                log.exception("expression-llm loop iteration crashed")
            self._stop.wait(self.POLL_INTERVAL_S)

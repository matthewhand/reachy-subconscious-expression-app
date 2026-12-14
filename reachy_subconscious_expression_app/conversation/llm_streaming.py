"""LLM request, SSE streaming, and tool dispatch mixin for local_pipeline."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from typing import Any, Optional


def _lp():
    from . import local_pipeline
    return local_pipeline


class _LlmStreamingMixin:
    """Chat completion payload construction, SSE streaming, and tool dispatch."""

    def _get_instructions(self) -> str:
        """Reachy persona + embodiment + tools; never the vendor generic script."""
        lp = _lp()
        text = ""
        try:
            from .reachy_prompt import ensure_reachy_contract, install as install_reachy
            try:
                install_reachy()
            except Exception:
                pass
            from reachy_mini_conversation_app.prompts import get_session_instructions
            instructions = get_session_instructions()
            if instructions and isinstance(instructions, str):
                text = instructions
            text = ensure_reachy_contract(text)
        except BaseException as e:
            lp.logger.warning(
                "Could not load session instructions (%s); using Reachy default", e)
            try:
                from .reachy_prompt import session_instructions
                text = session_instructions()
            except Exception:
                text = (
                    "You are Reachy, a physical robot in this room. "
                    "When asked to sleep, rest, or power down, call go_to_sleep."
                )
        if not text:
            from .reachy_prompt import session_instructions
            text = session_instructions()
        if "## SPEAKER TAGS" not in text:
            text = f"{text.rstrip()}\n\n{lp.remote_stt.SPEAKER_TAG_GUIDANCE}\n"
        return text

    def _llm_max_tokens(self) -> int:
        try:
            n = int(os.environ.get("LOCAL_LLM_MAX_TOKENS", "192"))
        except ValueError:
            n = 192
        return max(32, min(n, 512))

    def _llm_history(self) -> int:
        try:
            n = int(os.environ.get("LOCAL_LLM_HISTORY", "10"))
        except ValueError:
            n = 10
        return max(0, min(n, 40))

    def _llm_enable_thinking(self) -> bool:
        raw = (os.environ.get("LOCAL_LLM_ENABLE_THINKING") or "").strip().lower()
        return raw in ("1", "true", "yes", "on")

    def _llm_request_payload(
        self,
        user_text: str,
        model: Optional[str] = None,
        *,
        min_history: int = 0,
        tool_choice: Optional[str] = None,
        destination: Optional[str] = None,
    ) -> dict:
        """Streaming chat payload: capped tokens, bounded history, no thinking."""
        lp = _lp()
        del user_text  # history already holds the latest user turn
        dest = destination
        if dest is None:
            try:
                from ..core.processing_scope import chat_targets
                targets = chat_targets()
                dest = targets[0].destination if targets else None
            except Exception:
                dest = None
        if dest == "device":
            try:
                from ..core.processing_scope import (
                    device_max_tokens,
                    device_system_prompt,
                    filter_chat_tools,
                )
                instructions = device_system_prompt()
                max_tokens = device_max_tokens()
                tools = filter_chat_tools(
                    lp.installed_chat_tools(speaker_notes=False),
                    destination="device",
                )
            except Exception:
                instructions = self._get_instructions()
                max_tokens = self._llm_max_tokens()
                tools = lp.installed_chat_tools()
        else:
            instructions = self._get_instructions()
            max_tokens = self._llm_max_tokens()
            tools = lp.installed_chat_tools()
            try:
                from ..conscious.conv_tool_index import apply_tool_index, log_prompt_budget
                tools, instructions, meta = apply_tool_index(
                    tools, instructions, destination=dest,
                )
                log_prompt_budget(
                    lp.logger,
                    destination=dest,
                    enabled=bool(meta.get("enabled")),
                    tools=tools,
                    instructions=instructions,
                    index_text=str(meta.get("index_text") or ""),
                )
            except Exception:
                lp.logger.debug("tool index apply failed; using full native tools",
                                exc_info=True)
        self._last_chat_dest = dest
        if dest == "device":
            try:
                from ..conscious.conv_tool_index import log_prompt_budget
                log_prompt_budget(
                    lp.logger,
                    destination=dest,
                    enabled=False,
                    tools=tools,
                    instructions=instructions,
                )
            except Exception:
                pass
        tools, instructions, volatile = self._stabilize_prompt_prefix(
            dest, tools, instructions,
        )
        messages = [{"role": "system", "content": instructions}]
        hist = max(self._llm_history(), max(0, int(min_history)))
        if dest == "device":
            hist = min(hist, 4)
        if hist:
            messages.extend(self.conversation_history[-hist:])
        from .prompt_prefix import attach_volatile_to_last_user
        messages = attach_volatile_to_last_user(messages, volatile)
        model_id = model or self._llm_model
        # Tools before messages so llama.cpp's prompt-cache prefix
        # (tools + system) stays byte-stable while history grows.
        payload: dict[str, Any] = {"model": model_id}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        payload["messages"] = messages
        payload["stream"] = True
        payload["max_tokens"] = max_tokens
        payload["stream_options"] = {"include_usage": True}
        # Qwen3 thinking can burn 10+s before the first audible token.
        # Device sends top-level llama-server fields via no_think_fields.
        if dest != "device" and (
            not self._llm_enable_thinking()
            and "qwen" in (model_id or "").lower()
        ):
            payload["extra_body"] = {
                "enable_thinking": False,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        try:
            from ..core.processing_scope import no_think_fields
            payload.update(no_think_fields(dest))
        except Exception:
            pass
        return payload

    def _stabilize_prompt_prefix(
        self,
        dest: Optional[str],
        tools: list,
        instructions: str,
    ) -> tuple[list, str, str]:
        """Drop per-turn clock/notes from the system prompt; keep tools stable."""
        from .prompt_prefix import split_stable_and_volatile
        del dest  # destination only selects the builder above
        stable, volatile = split_stable_and_volatile(instructions)
        locked = list(tools or [])

        def _name(item: Any) -> str:
            fn = item.get("function") if isinstance(item, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                return str(fn["name"])
            return str((item or {}).get("name") or "") if isinstance(item, dict) else ""

        names = [_name(t) for t in locked]
        # Hybrid ads keep run_tool / hot / lookup order. Full catalogs sort
        # so a registry reshuffle cannot bust the llama.cpp prefix.
        if "run_tool" not in names:
            locked.sort(key=_name)
        return locked, stable, volatile

    async def _wrap_coroutine_safe(self, coro) -> None:
        """Wrap an async coroutine with error logging and output queue error delivery."""
        lp = _lp()
        try:
            await coro
        except asyncio.CancelledError:
            lp.logger.debug("Local pipeline: turn cancelled.")
            raise
        except Exception as e:
            lp.logger.error("Local pipeline turn error: %s", e, exc_info=True)
            await self.output_queue.put(
                lp.AdditionalOutputs({"role": "assistant", "content": f"[Error: {e}]"})
            )

    async def _safe_run_llm_and_tts(self, text: str) -> None:
        """Run LLM and TTS pipeline with error handling for background tasks."""
        await self._wrap_coroutine_safe(self._run_llm_and_tts(text))

    async def _finish_tts_worker(
        self,
        sentence_queue: asyncio.Queue,
        tts_task: asyncio.Task,
    ) -> None:
        """Unblock the TTS worker started for this turn."""
        if tts_task.done():
            return
        try:
            sentence_queue.put_nowait(None)
        except Exception:
            tts_task.cancel()
        try:
            await tts_task
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _speak_chat_unavailable(self) -> None:
        """Play the existing chat-unavailable line (or drop the turn)."""
        line = None
        try:
            from ..core.processing_scope import consume_unavailable_line
            line = consume_unavailable_line("chat_llm")
        except Exception:
            line = None
        if not line:
            try:
                from ..core.processing_scope import chat_unavailable_line
                line = chat_unavailable_line()
            except Exception:
                line = "I can't chat right now."
        if line:
            await self._stream_tts_sentence(line)
            await self._wait_for_queued_playback()

    def _tool_destination(self) -> Optional[str]:
        dest = getattr(self, "_last_chat_dest", None)
        if dest:
            return dest
        try:
            from ..core.processing_scope import current as scope_now
            return scope_now()
        except Exception:
            return None

    async def _dispatch_registry_tool(self, name: str, arguments: str) -> str:
        """Run one registry tool and return a JSON string for ``role: tool``."""
        lp = _lp()
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                args = {}
        except Exception:
            args = {}
        dest = self._tool_destination()
        if name in ("run_tool", "lookup_tool"):
            try:
                from ..conscious.conv_tool_index import (
                    LOOKUP_TOOL_NAME,
                    RUN_TOOL_NAME,
                    dispatch_run_tool,
                    lookup_tool_result,
                )
            except ImportError:
                return json.dumps({"ok": False, "error": "tool index unavailable"})
            try:
                if name == RUN_TOOL_NAME:
                    result = await dispatch_run_tool(
                        self.deps,
                        args.get("name"),
                        args.get("args") if "args" in args else {},
                        destination=dest,
                    )
                    return json.dumps(result)
                if name == LOOKUP_TOOL_NAME:
                    return json.dumps(
                        lookup_tool_result(args.get("name"), destination=dest)
                    )
            except Exception as exc:
                lp.logger.exception("hybrid tool dispatch failed")
                return json.dumps({"ok": False, "error": type(exc).__name__})
        tool = None
        try:
            from reachy_mini_conversation_app.tools import core_tools as core
            tool = (getattr(core, "ALL_TOOLS", None) or {}).get(name)
        except Exception:
            tool = None
        if tool is None:
            return json.dumps({"ok": False, "error": f"unknown tool {name}"})
        try:
            result = tool(self.deps, **args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as e:
            lp.logger.exception("chat tool %s failed", name)
            return json.dumps({"ok": False, "error": type(e).__name__})
        if isinstance(result, str):
            return result
        try:
            return json.dumps(result)
        except Exception:
            return json.dumps({"ok": False, "error": "unserializable tool result"})

    async def _apply_tool_calls(self, calls: list[dict]) -> list[str]:
        """Dispatch assembled calls via the registry and append tool messages."""
        lp = _lp()
        assistant_tc = [{
            "id": c["id"],
            "type": "function",
            "function": {"name": c["name"], "arguments": c["arguments"]},
        } for c in calls]
        self.conversation_history.append({
            "role": "assistant",
            "content": None,
            "tool_calls": assistant_tc,
        })
        results: list[str] = []
        for c in calls:
            lp.logger.info(
                "chat tool dispatch name=%s args=%s",
                c.get("name"),
                lp.redact_tool_args(c.get("arguments") or ""),
            )
            content = await self._dispatch_registry_tool(c["name"], c["arguments"])
            results.append(content)
            self.conversation_history.append({
                "role": "tool",
                "tool_call_id": c["id"],
                "content": content,
            })
        return results

    async def _after_text_reply(
        self,
        user_text: str,
        assistant_tokens: list[str],
        *,
        dest,
        post_url,
        llm_headers,
        model,
        end_llm_wait,
    ) -> bool:
        """Off-task guard, then sleep-intent fallback.

        Returns True when the judged text still needs to be enqueued
        (held JSON / retry / sleep line). Ordinary replies already
        streamed live and return False.
        """
        lp = _lp()
        from .off_task_reply import (
            NEUTRAL_LINE,
            OFF_TASK_RETRY_NOTE,
            is_off_task_reply,
        )

        replaced = False
        reply = "".join(assistant_tokens).strip()
        # Empty after a JSON-strip (#182) is the same as an off-task blob.
        if is_off_task_reply(reply) or not reply:
            assistant_tokens.clear()
            replaced = True
            try:
                retry = self._llm_request_payload(
                    user_text, model=model, destination=dest,
                    tool_choice="none",
                )
                msgs = list(retry.get("messages") or [])
                msgs.append({"role": "system", "content": OFF_TASK_RETRY_NOTE})
                retry["messages"] = msgs
                from ..core.processing_scope import device_chat_slot
                with device_chat_slot(dest):
                    async with self._http_client.stream(
                        "POST", post_url, headers=llm_headers, json=retry,
                        timeout=lp.llm_httpx_timeout(),
                    ) as response:
                        if response.status_code == 200:
                            await self._consume_chat_sse(
                                response, lp.SentenceChunker(),
                                asyncio.Queue(), assistant_tokens,
                                end_llm_wait, apply_tools=False,
                                enqueue=False,
                            )
            except Exception:
                lp.logger.warning("off-task reply retry failed; fail closed",
                                  exc_info=True)
            reply = "".join(assistant_tokens).strip()
            if is_off_task_reply(reply) or not reply:
                assistant_tokens.clear()
                assistant_tokens.append(NEUTRAL_LINE)
                lp.logger.warning(
                    "off-task reply guard: speaking explicit fallback %r",
                    NEUTRAL_LINE,
                )
        slept = await self._maybe_sleep_intent(
            user_text, dest=dest, post_url=post_url,
            llm_headers=llm_headers, model=model,
            already_sleep=False,
        )
        if slept:
            from .off_task_reply import NEUTRAL_LINE as _neutral
            now = "".join(assistant_tokens).strip()
            if (not now) or now == _neutral or is_off_task_reply(now):
                assistant_tokens.clear()
                assistant_tokens.append(lp.FALLBACK_SLEEP_LINE)
                replaced = True
        return replaced

    async def _maybe_sleep_intent(
        self,
        user_text: str,
        *,
        dest,
        post_url,
        llm_headers,
        model,
        already_sleep: bool = False,
    ) -> bool:
        """Classify sleep with a tiny LAN/device call; write the guardian verb.

        Opt-in (``REACHY_SLEEP_INTENT_CLASSIFIER``). Skipped when a sleep
        tool already ran this turn. Uses the device chat slot when dest
        is device so we do not race the on-robot llama-server.
        """
        lp = _lp()
        if already_sleep:
            return False
        try:
            from .sleep_intent import (
                classify_request_payload,
                may_classify,
                trigger_guardian_sleep,
                verdict_from_chat_response,
            )
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import device_chat_slot
            scope = scope_now()
            if not may_classify(scope=scope, destination=dest):
                return False
            body = classify_request_payload(user_text, model or self._llm_model)
            with device_chat_slot(dest):
                resp = await self._http_client.post(
                    post_url, headers=llm_headers, json=body, timeout=8.0,
                )
            if getattr(resp, "status_code", 0) != 200:
                return False
            yes = verdict_from_chat_response(resp.json())
            if yes is True:
                return bool(trigger_guardian_sleep(reason="classified sleep intent"))
            return False
        except Exception:
            lp.logger.info("sleep intent classify failed; fail closed")
            return False

    async def _consume_chat_sse(
        self,
        response,
        chunker,
        sentence_queue: asyncio.Queue,
        assistant_tokens: list[str],
        end_llm_wait,
        *,
        apply_tools: bool,
        first_content_s: float | None = None,
        stream_deadline_s: float | None = None,
        followup: bool = False,
        enqueue: bool = True,
    ) -> list[dict]:
        """Read one SSE chat stream. Feed content to TTS; assemble tool_calls.

        Wall-clock deadlines (issue #153) use ``time.monotonic()``. Keep-alive
        comments (``:``), empty frames, and reasoning-only deltas do not
        reset them. On deadline or cancel the HTTP stream is aclosed.
        One structured log line is emitted; it never includes message text.
        """
        lp = _lp()
        if first_content_s is None:
            first_limit = lp.llm_followup_deadline_s() if followup else lp.llm_first_content_s()
        else:
            first_limit = float(first_content_s)
        if stream_deadline_s is None:
            overall_limit = lp.llm_followup_deadline_s() if followup else lp.llm_stream_deadline_s()
        else:
            overall_limit = float(stream_deadline_s)

        tool_acc: dict = {}
        stream_san = getattr(self, "_llm_stream_sanitizer", None)
        if stream_san is None:
            stream_san = lp.SpeechTextSanitizer()
            self._llm_stream_sanitizer = stream_san
        started = lp.time.monotonic()
        t_first_frame: float | None = None
        t_first_content: float | None = None
        chunks = 0
        nbytes = 0
        keepalives = 0
        saw_reasoning = False
        got_content = False
        finish_reason = "none"
        fired: str | None = None
        cancelled = False
        held_sentences: list[str] = []
        released_speech = False

        async def _offer_sentence(sentence: str) -> None:
            """Stream live once the first sentence is speakable.

            JSON / off-task first sentences stay off the TTS queue so the
            reply guard can retry without a full-reply TTS delay on
            ordinary turns.
            """
            nonlocal released_speech
            if not enqueue or not sentence:
                return
            if released_speech:
                await sentence_queue.put(sentence)
                return
            held_sentences.append(sentence)
            probe = "".join(held_sentences).strip()
            try:
                from .off_task_reply import should_hold_speech
                hold = should_hold_speech(probe)
            except Exception:
                hold = False
            if hold:
                return
            for item in held_sentences:
                await sentence_queue.put(item)
            held_sentences.clear()
            released_speech = True

        def _deadline_which(now: float) -> str | None:
            if not got_content and now >= started + first_limit:
                return "followup" if followup else "first_content"
            if now >= started + overall_limit:
                return "followup" if followup else "stream"
            return None

        def _remain(now: float) -> float:
            overall = started + overall_limit
            if not got_content:
                return min(started + first_limit, overall) - now
            return overall - now

        async def _note_content() -> None:
            nonlocal got_content, t_first_content
            if t_first_content is None:
                t_first_content = lp.time.monotonic() - started
            got_content = True
            end_llm_wait()
            if self._turn_lat is not None:
                self._turn_lat.mark_llm_ttft()

        try:
            lines = response.aiter_lines()
            while True:
                now = lp.time.monotonic()
                which = _deadline_which(now)
                if which:
                    fired = which
                    await lp.aclose_sse(response)
                    break
                try:
                    line = await asyncio.wait_for(
                        anext(lines), timeout=max(_remain(now), 0.001),
                    )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    fired = _deadline_which(lp.time.monotonic()) or (
                        "followup" if followup else (
                            "first_content" if not got_content else "stream"
                        )
                    )
                    await lp.aclose_sse(response)
                    break

                if isinstance(line, bytes):
                    nbytes += len(line)
                    line = line.decode("utf-8", "replace")
                else:
                    nbytes += len(str(line).encode("utf-8", "replace"))
                if t_first_frame is None:
                    t_first_frame = lp.time.monotonic() - started
                    if self._turn_lat is not None:
                        self._turn_lat.mark_llm_headers()
                        mid = lp._header_get(response, "x-litellm-model-id")
                        if mid:
                            self._turn_lat.llm_model_id = mid
                    remaining = lp._header_get(
                        response, "x-ratelimit-remaining-tokens")
                    retry_after = lp._header_get(response, "retry-after")
                    if remaining or retry_after:
                        lp.logger.info(
                            "Local pipeline LLM ratelimit remaining_tokens=%s "
                            "retry_after=%s",
                            remaining or "-",
                            retry_after or "-",
                        )

                if not line:
                    continue
                if line.startswith(":"):
                    keepalives += 1
                    continue
                if not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if data_str == "[DONE]":
                    break
                chunks += 1
                try:
                    chunk_obj = json.loads(data_str)
                except Exception:
                    continue
                usage = chunk_obj.get("usage") or {}
                if usage and self._turn_lat is not None:
                    pt = usage.get("prompt_tokens")
                    ct = usage.get("completion_tokens")
                    if pt is not None:
                        self._turn_lat.prompt_tokens = int(pt)
                    if ct is not None:
                        self._turn_lat.completion_tokens = int(ct)
                choice = (chunk_obj.get("choices") or [{}])[0] or {}
                if choice.get("finish_reason"):
                    finish_reason = str(choice.get("finish_reason"))
                delta = choice.get("delta") or {}
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    saw_reasoning = True
                if apply_tools:
                    tcs = delta.get("tool_calls")
                    if tcs:
                        lp.merge_tool_call_delta(tool_acc, tcs)
                        await _note_content()
                text = delta.get("content") or ""
                if not text:
                    continue
                await _note_content()
                # Root leak: memory / de-dup tool JSON (is_duplicate, uuid,
                # summary, …) must never enter the reply stream. The
                # sanitizer also drops leftover blobs as a backstop.
                if lp.looks_like_json_blob(text):
                    continue
                # Layer 1: strip markdown as tokens arrive, before history,
                # the web UI transcript, or sentence chunking. TTS still
                # sanitizes again at the speak choke (layer 2).
                text = stream_san.feed(text).text
                if not text or lp.looks_like_json_blob(text):
                    continue
                assistant_tokens.append(text)
                for sentence in chunker.feed(text):
                    await _offer_sentence(sentence)
        except asyncio.CancelledError:
            cancelled = True
            await lp.aclose_sse(response)
            raise
        finally:
            end_llm_wait()
            assembled = lp.finished_tool_calls(tool_acc) if apply_tools else []
            if not cancelled:
                # A follow-up completion reuses this sanitizer. Hold carry
                # (open fence / unclosed **) so the next SSE can close it.
                if assembled:
                    stream_san.discard_open_tool_block()
                else:
                    leftover = stream_san.flush().text
                    if leftover and not lp.looks_like_json_blob(leftover):
                        assistant_tokens.append(leftover)
                        for sentence in chunker.feed(leftover):
                            await sentence_queue.put(sentence)
                remaining = chunker.flush()
                if remaining:
                    await _offer_sentence(remaining)
                if enqueue and held_sentences and not released_speech:
                    probe = "".join(assistant_tokens).strip() or "".join(
                        held_sentences).strip()
                    try:
                        from .off_task_reply import is_off_task_reply
                        off = is_off_task_reply(probe)
                    except Exception:
                        off = False
                    if not off:
                        for item in held_sentences:
                            await sentence_queue.put(item)
                        held_sentences.clear()
                        released_speech = True
            if self._turn_lat is not None:
                self._turn_lat.mark_llm_total()
            pt = getattr(self._turn_lat, "prompt_tokens", None) if self._turn_lat else None
            ct = getattr(self._turn_lat, "completion_tokens", None) if self._turn_lat else None
            n_tools = 0
            if apply_tools:
                try:
                    n_tools = len(lp.finished_tool_calls(tool_acc))
                except Exception:
                    n_tools = len(tool_acc)
            lp.logger.info(
                "LLM stream chunks=%d bytes=%d keepalives=%d reasoning=%s "
                "t_first_frame=%s t_first_content=%s finish_reason=%s "
                "tool_calls=%d deadline=%s prompt_tokens=%s completion_tokens=%s",
                chunks,
                nbytes,
                keepalives,
                "yes" if saw_reasoning else "no",
                lp._fmt_sse_t(t_first_frame),
                lp._fmt_sse_t(t_first_content),
                finish_reason,
                n_tools,
                fired or "none",
                "-" if pt is None else str(pt),
                "-" if ct is None else str(ct),
            )
        if fired:
            raise lp.LlmStreamDeadline(fired)
        return assembled if apply_tools else []

    async def _run_llm_and_tts(self, user_text: str) -> bool:
        """Stream chat completions from LLM, chunk into sentences, and stream TTS.

        Returns True when a model answered. Failed turns are not added to
        chat history (issue #161).
        """
        lp = _lp()
        self._llm_stream_sanitizer = lp.SpeechTextSanitizer()
        circ = lp.get_circuit()
        if circ.is_open():
            if circ.consume_moment_line():
                await self._stream_tts_sentence(lp.MOMENT_LINE)
                await self._wait_for_queued_playback()
            self._drop_failed_user_turn()
            return False
        if self._turn_lat is None:
            self._begin_turn_latency()
        self._turn_lat.preview = lp._preview_transcript(user_text)
        self._ensure_http_client()

        payload = self._llm_request_payload(user_text)

        gen = self._turn_gen
        sentence_queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        from .directive_echo import internal_directive
        tts_task = asyncio.create_task(self._tts_worker(
            sentence_queue, gen=gen, directive=internal_directive(user_text)))
        assistant_tokens: list[str] = []

        scope_label = "unknown"
        targets: list = []
        models_to_try: list[str] = []
        try:
            from ..core.processing_scope import (
                allows,
                chat_completions_url,
                chat_models,
                chat_targets,
                classify_url,
                current as scope_now,
                format_chat_targets,
            )
            scope_label = scope_now()
            targets = list(chat_targets())
            if not targets and scope_label == "cloud":
                dest = classify_url(self._llm_url) if self._llm_url else "cloud"
                if allows("chat_llm", dest):
                    for name in chat_models(self._llm_model, self._llm_fallback_model):
                        url = self._llm_url or chat_completions_url(self._llm_url)
                        if url:
                            from ..core.processing_scope import ServiceTarget
                            targets.append(ServiceTarget(
                                "chat_llm", dest, url, name,
                            ))
            models_to_try = [t.model for t in targets]
            lp.logger.info(
                "Local pipeline: _run_llm_and_tts starting (chars=%d, "
                "targets=%s scope=%s)",
                len(user_text or ""),
                format_chat_targets(targets),
                scope_label,
            )
        except Exception:
            targets = []
            models_to_try = []
            try:
                from ..core.processing_scope import current as scope_now
                scope_label = scope_now()
            except Exception:
                scope_label = "unknown"
            if scope_label == "cloud":
                models_to_try = [self._llm_model]
                if (
                    self._llm_fallback_model
                    and self._llm_fallback_model != self._llm_model
                ):
                    models_to_try.append(self._llm_fallback_model)
                lp.logger.exception(
                    "Local pipeline: chat_targets failed; cloud fallback "
                    "models=%s scope=%s",
                    models_to_try, scope_label,
                )
            else:
                lp.logger.exception(
                    "Local pipeline: chat_targets failed; fail-closed "
                    "(send nothing) targets=[] scope=%s",
                    scope_label,
                )
            lp.logger.info(
                "Local pipeline: _run_llm_and_tts starting (chars=%d, "
                "targets=[] scope=%s)",
                len(user_text or ""),
                scope_label,
            )
        if not models_to_try:
            await self._finish_tts_worker(sentence_queue, tts_task)
            await self._speak_chat_unavailable()
            self._drop_failed_user_turn()
            return False

        from ..conscious import conv_mode_tool as _mode_tool
        from ..core.cpu_budget import heavy_inference
        _llm_wait = heavy_inference("llm")
        _llm_wait.__enter__()  # until the first token (or the stream ends)
        _llm_wait_open = True
        _mode_tool.defer_mode_writes(True)

        def _end_llm_wait() -> None:
            nonlocal _llm_wait_open
            if _llm_wait_open:
                _llm_wait_open = False
                _llm_wait.__exit__(None, None, None)

        try:
            stream_succeeded = False
            follow_dest = None
            follow_url = None
            follow_headers: dict | None = None
            pending_tools: list[dict] = []
            first_deadline: Any = None
            last_http_retry: Any = None
            payload = {}
            chunker = lp.SentenceChunker()
            pair_list = list(targets) if targets else [
                type("T", (), {"model": m, "url": self._llm_url, "destination": "cloud"})()
                for m in models_to_try
            ]
            try:
                from ..core.processing_scope import (
                    current as scope_now,
                    model_allowed_for_scope,
                )
                scope_now_val = scope_now()
            except Exception:
                scope_now_val = scope_label
                model_allowed_for_scope = None  # type: ignore[assignment]
            kept = []
            for target in pair_list:
                model_candidate = getattr(target, "model", None) or self._llm_model
                dest = getattr(target, "destination", None)
                if scope_now_val != "cloud":
                    allowed = False
                    try:
                        if model_allowed_for_scope is not None:
                            allowed = bool(model_allowed_for_scope(model_candidate))
                    except Exception:
                        allowed = False
                    if not allowed:
                        lp.logger.error(
                            "Local pipeline: refuse model=%s dest=%s scope=%s "
                            "(not in LAN/device allow-list)",
                            model_candidate, dest, scope_now_val,
                        )
                        continue
                kept.append(target)
            pair_list = kept
            if not pair_list:
                _end_llm_wait()
                await sentence_queue.put(None)
                await tts_task
                await self._speak_chat_unavailable()
                self._drop_failed_user_turn()
                return False
            for i, target in enumerate(pair_list):
                model_candidate = getattr(target, "model", None) or self._llm_model
                dest = getattr(target, "destination", None)
                post_url = getattr(target, "url", None) or self._llm_url
                lp.logger.info(
                    "Local pipeline: LLM attempt model=%s dest=%s scope=%s",
                    model_candidate, dest, scope_now_val,
                )
                payload = self._llm_request_payload(
                    user_text, model=model_candidate, destination=dest,
                )
                llm_headers = {"Content-Type": "application/json"}
                fallback_key = (
                    os.environ.get("OPENAI_API_KEY")
                    or os.environ.get("LOCAL_LLM_KEY")
                )
                try:
                    from ..core.processing_scope import key_for_url
                    llm_key = key_for_url(post_url, fallback_key)
                except Exception:
                    llm_key = fallback_key
                if llm_key:
                    llm_headers["Authorization"] = f"Bearer {llm_key}"
                has_next_model = i + 1 < len(pair_list)
                max_attempts = 2
                from ..core.processing_scope import device_chat_slot
                with device_chat_slot(dest):
                    for attempt in range(1, max_attempts + 1):
                        try:
                            async with self._http_client.stream(
                                "POST", post_url, headers=llm_headers, json=payload,
                                timeout=lp.llm_httpx_timeout(),
                            ) as response:
                                if response.status_code == 429 or (
                                    500 <= int(response.status_code) <= 599
                                ):
                                    raise lp._llm_retry_from_response(response)
                                if response.status_code != 200:
                                    err_body = await response.aread()
                                    raise RuntimeError(
                                        f"LLM request ({model_candidate}) failed ({response.status_code}): "
                                        f"{err_body.decode('utf-8', 'replace')[:200]}"
                                    )
                                if self._turn_lat is not None:
                                    self._turn_lat.llm_model_id = model_candidate
                                chunker = lp.SentenceChunker()
                                pending_tools = await self._consume_chat_sse(
                                    response, chunker, sentence_queue,
                                    assistant_tokens, _end_llm_wait,
                                    apply_tools=True,
                                    first_content_s=lp.llm_first_content_s(dest),
                                )
                                stream_succeeded = True
                                follow_dest = dest
                                follow_url = post_url
                                follow_headers = llm_headers
                                break
                        except lp.LlmStreamDeadline as e:
                            # Do not retry: keep-alives would just burn another budget.
                            first_deadline = e
                            break
                        except (lp.httpx.ConnectError, lp.httpx.ConnectTimeout) as e:
                            if self._turn_lat is not None:
                                self._turn_lat.retry += 1
                            lp.logger.warning(
                                "Local pipeline LLM (%s) connect attempt %d/%d failed: "
                                "%s %r",
                                model_candidate, attempt, max_attempts,
                                type(e).__name__, e,
                            )
                            await self._reset_http_client(
                                f"connect:{type(e).__name__}")
                            if has_next_model:
                                break
                            if attempt == max_attempts:
                                first_deadline = lp.LlmStreamDeadline("connect")
                                break
                            continue
                        except lp._LlmHttpRetry as e:
                            if self._turn_lat is not None:
                                self._turn_lat.retry += 1
                            last_http_retry = e
                            lp.logger.warning(
                                "Local pipeline LLM (%s) HTTP %s attempt %d/%d: %s",
                                model_candidate, e.status, attempt, max_attempts,
                                e.reason,
                            )
                            short_after = (
                                e.retry_after is not None and e.retry_after <= 2.0
                            )
                            retry_primary = attempt < max_attempts and (
                                short_after or not has_next_model
                            )
                            if retry_primary:
                                await asyncio.sleep(lp.http_backoff_s(
                                    attempt, e.retry_after))
                                continue
                            if has_next_model:
                                break
                            first_deadline = lp.LlmStreamDeadline("http")
                            break
                        except (lp.httpx.HTTPError, RuntimeError) as e:
                            if self._turn_lat is not None:
                                self._turn_lat.retry += 1
                            if assistant_tokens or (
                                attempt == max_attempts
                                and lp.is_last_model_try(models_to_try, model_candidate)
                            ):
                                raise
                            lp.logger.warning(
                                "Local pipeline LLM (%s) attempt %d/%d failed: %s; retrying...",
                                model_candidate,
                                attempt,
                                max_attempts,
                                e,
                            )
                            if attempt < max_attempts:
                                await asyncio.sleep(lp.http_backoff_s(attempt))
                if stream_succeeded or first_deadline is not None:
                    break

            if stream_succeeded and not pending_tools:
                replaced = await self._after_text_reply(
                    user_text,
                    assistant_tokens,
                    dest=dest,
                    post_url=post_url,
                    llm_headers=llm_headers,
                    model=(payload.get("model") if payload else None)
                    or model_candidate,
                    end_llm_wait=_end_llm_wait,
                )
                if replaced:
                    judged = "".join(assistant_tokens).strip()
                    if judged:
                        await sentence_queue.put(judged)
            if stream_succeeded and pending_tools:
                tool_results = await self._apply_tool_calls(pending_tools)
                from .tool_confirm import confirmation_for
                confirm = confirmation_for(pending_tools, tool_results)
                if confirm:
                    confirm = lp.prepare_speech_text(confirm)
                    assistant_tokens.append(confirm)
                    await sentence_queue.put(confirm)
                    pending_tools = []
            if stream_succeeded and pending_tools:
                from ..core.processing_scope import device_chat_slot as _slot
                # Same endpoint and destination as the turn that made the
                # tool call (a LAN proxy or device target, not LOCAL_LLM_URL).
                dest = follow_dest if follow_dest is not None else dest
                post_url = follow_url or post_url
                llm_headers = follow_headers or llm_headers
                follow = self._llm_request_payload(
                    user_text, min_history=1 + len(pending_tools),
                    tool_choice="none", destination=dest,
                )
                follow["model"] = payload.get("model") or self._llm_model
                # HarmonyError if tools are dropped while the messages
                # still carry the assistant tool call + results.
                with _slot(dest):
                    for follow_attempt in (1, 2):
                        try:
                            async with self._http_client.stream(
                                "POST", post_url, headers=llm_headers,
                                json=follow, timeout=lp.llm_httpx_timeout(),
                            ) as response:
                                if response.status_code == 429 or (
                                    500 <= int(response.status_code) <= 599
                                ):
                                    raise lp._llm_retry_from_response(response)
                                if response.status_code != 200:
                                    err_body = await response.aread()
                                    raise RuntimeError(
                                        f"LLM follow-up failed ({response.status_code}): "
                                        f"{err_body.decode('utf-8', 'replace')[:200]}"
                                    )
                                await self._consume_chat_sse(
                                    response, lp.SentenceChunker(), sentence_queue,
                                    assistant_tokens, _end_llm_wait,
                                    apply_tools=False,
                                    followup=True,
                                )
                            break
                        except lp.LlmStreamDeadline:
                            break
                        except (lp.httpx.ConnectError, lp.httpx.ConnectTimeout) as e:
                            lp.logger.warning(
                                "Local pipeline LLM follow-up connect attempt "
                                "%d/2 failed: %s %r",
                                follow_attempt, type(e).__name__, e,
                            )
                            await self._reset_http_client(
                                f"follow-up-connect:{type(e).__name__}")
                        except lp._LlmHttpRetry as e:
                            last_http_retry = e
                            lp.logger.warning(
                                "Local pipeline LLM follow-up HTTP %s "
                                "attempt %d/2: %s",
                                e.status, follow_attempt, e.reason,
                            )
                            if follow_attempt < 2:
                                await asyncio.sleep(lp.http_backoff_s(
                                    follow_attempt, e.retry_after))
                        except (lp.httpx.HTTPError, RuntimeError) as e:
                            lp.logger.warning(
                                "Local pipeline LLM follow-up attempt %d/2 failed: %s",
                                follow_attempt, e,
                            )
                if not assistant_tokens:
                    line = (
                        lp.FALLBACK_SLEEP_LINE
                        if any(c.get("name") in lp._SLEEP_TOOL_NAMES
                               for c in pending_tools)
                        else lp.FALLBACK_TOOL_LINE
                    )
                    line = lp.prepare_speech_text(line)
                    assistant_tokens.append(line)
                    await sentence_queue.put(line)
            elif first_deadline is not None and not assistant_tokens:
                line = lp.prepare_speech_text(lp.FALLBACK_THINKING_LINE)
                assistant_tokens.append(line)
                await sentence_queue.put(line)

        except asyncio.CancelledError:
            _end_llm_wait()
            # Issue #56 (C7): barge-in — cancel the TTS worker instead of
            # awaiting it, so no more audio for this turn is synthesised and
            # queued after the drain. Drop the stashed Sleep verb: the
            # confirmation was not spoken (issue #147 / #149).
            tts_task.cancel()
            self._set_reply_playback(False)
            raise
        except BaseException:
            _end_llm_wait()
            # LLM failure: still speak what was already generated, then raise.
            await sentence_queue.put(None)
            await tts_task
            await self._wait_for_queued_playback()
            _mode_tool.flush_deferred_mode_writes()
            raise
        else:
            _end_llm_wait()
            # Signal TTS worker completion and await it
            await sentence_queue.put(None)
            await tts_task
            # Sleep clears the player queue; wait until playback has actually
            # ended, not just until synthesis finished (issue #149).
            await self._wait_for_queued_playback()
            _mode_tool.flush_deferred_mode_writes()
        finally:
            _mode_tool.defer_mode_writes(False)
            if self._turn_lat is not None:
                if self._turn_lat.llm_total_s is None:
                    self._turn_lat.mark_llm_total()
                self._turn_lat.emit()
            self._set_reply_playback(False)

        if not self._is_current_gen(gen):
            return False
        if stream_succeeded:
            lp.get_circuit().note_success()
            assistant_full_text = "".join(assistant_tokens).strip()
            if assistant_full_text:
                self.conversation_history.append(
                    {"role": "assistant", "content": assistant_full_text})
                await self.output_queue.put(lp.AdditionalOutputs(
                    {"role": "assistant", "content": assistant_full_text}))
            return True
        if last_http_retry is not None:
            lp.get_circuit().note_http_failure(last_http_retry.retry_after)
        self._drop_failed_user_turn()
        return False

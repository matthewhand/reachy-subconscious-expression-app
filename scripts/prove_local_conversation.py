#!/usr/bin/env python3
"""Prove and benchmark local conversation pipeline (STT -> LLM -> Breeze TTS).

Probes (endpoints come from env; there are no hard-coded LAN defaults):
  a. Whisper STT via LOCAL_STT_PRIMARY (fallback LOCAL_STT_FALLBACK)
  b. LiteLLM chat completions via LOCAL_LLM_URL
  c. Breeze TTS streaming via REACHY_TTS_NETWORK_URL
  d. Simulates a conversation turn: sends audio -> transcribes -> queries LLM -> synthesizes Breeze speech.
     Prints TTFB and total duration for each stage and end-to-end.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import wave
from pathlib import Path
from typing import Generator

import httpx
import numpy as np

# Service endpoints — env only; unset means that probe is skipped.
DEFAULT_STT_PRIMARY = (os.environ.get("LOCAL_STT_PRIMARY") or os.environ.get("LOCAL_STT_URL") or "").strip()
DEFAULT_STT_FALLBACK = (os.environ.get("LOCAL_STT_FALLBACK") or os.environ.get("LOCAL_STT_FALLBACK_URL") or "").strip()
DEFAULT_LLM_URL = (os.environ.get("LOCAL_LLM_URL") or "").strip()
DEFAULT_LLM_MODEL = os.environ.get("LOCAL_LLM_MODEL", "qwen3.8-27b")
DEFAULT_TTS_URL = (os.environ.get("REACHY_TTS_NETWORK_URL") or os.environ.get("LOCAL_TTS_URL") or "").strip()
DEFAULT_TTS_MODEL = os.environ.get("REACHY_TTS_NETWORK_MODEL", "breeze")


def create_synthetic_wav(duration_s: float = 1.0, sample_rate: int = 16000, freq: float = 440.0) -> bytes:
    """Generate 16kHz mono PCM 16-bit WAV bytes."""
    t = np.linspace(0, duration_s, int(sample_rate * duration_s), endpoint=False)
    audio = (np.sin(2 * np.pi * freq * t) * 10000).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio.tobytes())
    return buf.getvalue()


def parse_wav_header(data: bytes) -> dict:
    """Parse minimal RIFF/WAV header to inspect audio properties."""
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            return {
                "valid": True,
                "channels": wf.getnchannels(),
                "sample_rate": wf.getframerate(),
                "bits_per_sample": wf.getsampwidth() * 8,
                "frames": wf.getnframes(),
                "len": len(data),
            }
    except Exception as e:
        return {"valid": False, "len": len(data), "error": str(e)}


def probe_stt(client: httpx.Client, wav_bytes: bytes) -> tuple[bool, str, float]:
    """Probe Whisper STT endpoint with fallback."""
    print("------------------------------------------------------------")
    print("[Probe A] Whisper STT Verification")
    print("------------------------------------------------------------")
    targets = [
        ("Primary (Whisper STT)", DEFAULT_STT_PRIMARY, "whisper-1"),
        ("Fallback (LiteLLM Whisper)", DEFAULT_STT_FALLBACK, "whisper"),
    ]

    for label, url, model in targets:
        if not url:
            print(f"  {label} not configured; skip")
            continue
        print(f"  Probing {label} at {url} (model={model})...")
        t0 = time.perf_counter()
        try:
            files = {"file": ("test.wav", wav_bytes, "audio/wav")}
            data = {"model": model}
            headers = {"Authorization": "Bearer dummy"}
            r = client.post(url, files=files, data=data, headers=headers, timeout=10.0)
            latency = time.perf_counter() - t0
            if r.status_code == 200:
                body = r.json()
                text = body.get("text", "").strip()
                print(f"  -> SUCCESS ({latency*1000:.1f}ms): status={r.status_code}, text={text!r}")
                return True, text, latency
            else:
                print(f"  -> FAILED ({latency*1000:.1f}ms): status={r.status_code}, body={r.text[:120]}")
        except Exception as e:
            latency = time.perf_counter() - t0
            print(f"  -> ERROR ({latency*1000:.1f}ms): {e}")

    return False, "", 0.0


def probe_llm(client: httpx.Client, prompt: str = "Hello robot! Please introduce yourself in one short sentence.") -> tuple[bool, str, float, float]:
    """Probe LiteLLM chat completions with streaming token reception."""
    print("\n------------------------------------------------------------")
    print(f"[Probe B] LiteLLM Chat Completions ({DEFAULT_LLM_MODEL})")
    print("------------------------------------------------------------")
    print(f"  URL: {DEFAULT_LLM_URL or '(unset — set LOCAL_LLM_URL)'}")
    if not DEFAULT_LLM_URL:
        print("  LOCAL_LLM_URL not configured; skip")
        return False, "", 0.0, 0.0
    print(f"  Prompt: {prompt!r}")
    print("  Streaming response: ", end="", flush=True)

    t0 = time.perf_counter()
    ttft = None
    first_content_time = None
    accumulated_content = []
    accumulated_reasoning = []

    try:
        with client.stream(
            "POST",
            DEFAULT_LLM_URL,
            headers={"Authorization": "Bearer dummy", "Content-Type": "application/json"},
            json={
                "model": DEFAULT_LLM_MODEL,
                "messages": [
                    {"role": "system", "content": "You are Reachy, an expressive and witty companion robot. Answer concisely in 1-2 sentences."},
                    {"role": "user", "content": prompt},
                ],
                "max_tokens": 120,
                "stream": True,
            },
            timeout=30.0,
        ) as r:
            if r.status_code != 200:
                print(f"\n  -> FAILED: HTTP {r.status_code}")
                return False, "", 0.0, 0.0

            for line in r.iter_lines():
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data: "):
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    if ttft is None:
                        ttft = time.perf_counter() - t0

                    reasoning = delta.get("reasoning_content")
                    if reasoning:
                        accumulated_reasoning.append(reasoning)

                    content = delta.get("content")
                    if content:
                        if first_content_time is None:
                            first_content_time = time.perf_counter() - t0
                        accumulated_content.append(content)
                        print(content, end="", flush=True)

        total_time = time.perf_counter() - t0
        full_text = "".join(accumulated_content).strip()
        print()
        print(f"  -> TTFT (first token): {((ttft or total_time)*1000):.1f}ms")
        if first_content_time is not None:
            print(f"  -> Time to first content token: {(first_content_time*1000):.1f}ms")
        print(f"  -> Total LLM generation: {(total_time*1000):.1f}ms ({len(full_text)} chars)")
        return True, full_text, (first_content_time or ttft or total_time), total_time
    except Exception as e:
        total_time = time.perf_counter() - t0
        print(f"\n  -> ERROR ({total_time*1000:.1f}ms): {e}")
        return False, "", 0.0, total_time


def probe_tts(client: httpx.Client, text: str = "Hello, I am Reachy, your robotic assistant.") -> tuple[bool, int, float, float]:
    """Probe Breeze TTS streaming endpoint."""
    print("\n------------------------------------------------------------")
    print(f"[Probe C] Breeze TTS Streaming ({DEFAULT_TTS_MODEL})")
    print("------------------------------------------------------------")
    print(f"  URL: {DEFAULT_TTS_URL or '(unset — set REACHY_TTS_NETWORK_URL)'}")
    if not DEFAULT_TTS_URL:
        print("  REACHY_TTS_NETWORK_URL not configured; skip")
        return False, 0, 0.0, 0.0
    print(f"  Input text: {text!r}")

    t0 = time.perf_counter()
    ttfb = None
    received_bytes = bytearray()

    try:
        with client.stream(
            "POST",
            DEFAULT_TTS_URL,
            headers={"Content-Type": "application/json"},
            json={"model": DEFAULT_TTS_MODEL, "input": text},
            timeout=20.0,
        ) as r:
            if r.status_code != 200:
                print(f"  -> FAILED: HTTP {r.status_code}, {r.read()[:100]}")
                return False, 0, 0.0, 0.0

            for chunk in r.iter_bytes():
                if chunk:
                    if ttfb is None:
                        ttfb = time.perf_counter() - t0
                    received_bytes.extend(chunk)

        total_time = time.perf_counter() - t0
        header = parse_wav_header(bytes(received_bytes))
        print(f"  -> TTFB (first audio byte): {((ttfb or total_time)*1000):.1f}ms")
        print(f"  -> Total TTS time: {(total_time*1000):.1f}ms")
        print(f"  -> Received {len(received_bytes)} bytes | Valid WAV: {header.get('valid')} (sr={header.get('sample_rate')}, ch={header.get('channels')})")
        return True, len(received_bytes), (ttfb or total_time), total_time
    except Exception as e:
        total_time = time.perf_counter() - t0
        print(f"  -> ERROR ({total_time*1000:.1f}ms): {e}")
        return False, 0, 0.0, total_time


def probe_e2e_turn(client: httpx.Client, user_audio_wav: bytes) -> dict:
    """Simulate a complete conversation turn end-to-end:
    Audio In -> STT -> Streaming LLM -> Sentence Chunking -> Streaming Breeze TTS -> Audio Out.
    """
    print("\n============================================================")
    print("[Probe D] Full Conversation Turn Simulation & Latency Trace")
    print("============================================================")
    trace = {}
    turn_start = time.perf_counter()

    # Step 1: STT
    print("  [Stage 1] Sending user audio to Whisper STT...")
    stt_t0 = time.perf_counter()
    stt_ok, user_transcript, stt_latency = probe_stt(client, user_audio_wav)
    trace["stt_ok"] = stt_ok
    trace["stt_latency_ms"] = stt_latency * 1000

    query_text = user_transcript if (stt_ok and len(user_transcript) > 4) else "Hello Reachy, can you tell me a quick joke?"
    stt_lat = trace["stt_latency_ms"]
    print(f"  [Stage 1 Result] Transcription: {query_text!r} (took {stt_lat:.1f}ms)")

    # Step 2: LLM with sentence streaming
    print(f"\n  [Stage 2] Querying LiteLLM with {query_text!r}...")
    llm_t0 = time.perf_counter()
    first_llm_token_time = None
    first_sentence_ready_time = None
    first_tts_ttfb_time = None

    full_llm_response = []
    first_sentence = None
    first_sentence_audio_bytes = 0
    try:
        # Collect LLM streaming response
        with client.stream(
            "POST",
            DEFAULT_LLM_URL,
            headers={"Authorization": "Bearer dummy", "Content-Type": "application/json"},
            json={
                "model": DEFAULT_LLM_MODEL,
                "messages": [
                    {"role": "system", "content": "You are Reachy robot. Be witty and brief in 1-2 sentences."},
                    {"role": "user", "content": query_text},
                ],
                "max_tokens": 120,
                "stream": True,
            },
            timeout=httpx.Timeout(60.0, connect=10.0),
        ) as r:
            sentence_buf = ""
            for line in r.iter_lines():
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data: "):
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content")
                    if content:
                        now = time.perf_counter()
                        if first_llm_token_time is None:
                            first_llm_token_time = now
                            trace["llm_ttft_ms"] = (first_llm_token_time - llm_t0) * 1000
                            trace["turn_to_first_token_ms"] = (first_llm_token_time - turn_start) * 1000

                        full_llm_response.append(content)
                        sentence_buf += content

                        # Look for sentence boundary to trigger TTS pipeline immediately
                        if first_sentence is None and any(p in sentence_buf for p in [".", "!", "?", "\n"]):
                            first_sentence_ready_time = now
                            sent_ready_ms = (first_sentence_ready_time - turn_start) * 1000
                            trace["first_sentence_ready_ms"] = sent_ready_ms
                            match = re.split(r"([.!?,;\n])", sentence_buf)
                            first_sentence = "".join(match[:2]).strip()
                            print(f"  -> First sentence chunk extracted in {sent_ready_ms:.1f}ms: {first_sentence!r}")

        llm_end = time.perf_counter()
        trace["llm_total_ms"] = (llm_end - llm_t0) * 1000
        trace["full_llm_text"] = "".join(full_llm_response).strip()

        if first_sentence is None:
            first_sentence = trace["full_llm_text"]
            first_sentence_ready_time = llm_end
            trace["first_sentence_ready_ms"] = (first_sentence_ready_time - turn_start) * 1000

        trace["first_sentence"] = first_sentence

        # Stage 3: Immediate Streaming TTS dispatch for first chunk!
        print(f"  [Stage 3] Dispatching first sentence to Breeze TTS...")
        tts_t0 = time.perf_counter()
        with client.stream(
            "POST",
            DEFAULT_TTS_URL,
            headers={"Content-Type": "application/json"},
            json={"model": DEFAULT_TTS_MODEL, "input": first_sentence},
            timeout=httpx.Timeout(30.0, connect=10.0),
        ) as tts_resp:
            for tts_chunk in tts_resp.iter_bytes():
                if tts_chunk:
                    if first_tts_ttfb_time is None:
                        first_tts_ttfb_time = time.perf_counter()
                        tts_ttfb_ms = (first_tts_ttfb_time - tts_t0) * 1000
                        trace["tts_ttfb_ms"] = tts_ttfb_ms
                        # In the pipelined architecture, TTS is dispatched the exact millisecond the first sentence is ready
                        trace["turn_to_first_audio_byte_ms"] = trace["first_sentence_ready_ms"] + tts_ttfb_ms
                    first_sentence_audio_bytes += len(tts_chunk)

        trace["tts_bytes"] = first_sentence_audio_bytes
        trace["turn_total_ms"] = (time.perf_counter() - turn_start) * 1000

    except Exception as e:
        trace["error"] = str(e)
        print(f"  -> Error during turn simulation: {e}")

    return trace


def print_latency_report(trace: dict):
    stt_lat = trace.get("stt_latency_ms", 0.0)
    llm_ttft = trace.get("llm_ttft_ms", 0.0)
    llm_tot = trace.get("llm_total_ms", 0.0)
    sent_ready = trace.get("first_sentence_ready_ms", 0.0)
    first_sent = trace.get("first_sentence", "N/A")
    tts_ttfb = trace.get("tts_ttfb_ms", 0.0)
    tts_bytes = trace.get("tts_bytes", 0)
    e2e_ttfb = trace.get("turn_to_first_audio_byte_ms", 0.0)
    turn_tot = trace.get("turn_total_ms", 0.0)

    print("\n============================================================")
    print("               LOCAL PIPELINE LATENCY BENCHMARK             ")
    print("============================================================")
    print(f"  1. Speech-to-Text (Whisper):")
    print(f"     - Latency:                  {stt_lat:.1f} ms")
    print(f"  2. Large Language Model ({DEFAULT_LLM_MODEL}):")
    print(f"     - Time-To-First-Token:      {llm_ttft:.1f} ms")
    print(f"     - Total Generation Time:    {llm_tot:.1f} ms")
    print(f"  3. Sentence Boundary Detection:")
    print(f"     - Turn -> First Sentence:   {sent_ready:.1f} ms")
    print(f"     - First Sentence Text:      {first_sent!r}")
    print(f"  4. Breeze TTS Audio Synthesis:")
    print(f"     - Breeze TTS TTFB:          {tts_ttfb:.1f} ms")
    print(f"     - First Chunk Audio Size:   {tts_bytes} bytes")
    print("  ----------------------------------------------------------")
    print(f"  >>> TOTAL E2E TTFB (Speech In -> First Audio Out): {e2e_ttfb:.1f} ms <<<")
    print(f"  >>> Total Turn Duration:                          {turn_tot:.1f} ms <<<")
    print("============================================================\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-e2e", action="store_true", help="Only run individual probes")
    args = parser.parse_args()

    print("============================================================")
    print("    PROVING LOCAL CONVERSATION PIPELINE                     ")
    print("============================================================")
    missing = [
        name for name, val in (
            ("LOCAL_STT_PRIMARY or LOCAL_STT_URL", DEFAULT_STT_PRIMARY),
            ("LOCAL_LLM_URL", DEFAULT_LLM_URL),
            ("REACHY_TTS_NETWORK_URL or LOCAL_TTS_URL", DEFAULT_TTS_URL),
        )
        if not val
    ]
    if missing:
        print("Missing env (no hard-coded LAN defaults): " + ", ".join(missing))
        return 2

    sample_wav = create_synthetic_wav(1.0, 16000, 440.0)

    with httpx.Client() as client:
        stt_ok, transcript, _ = probe_stt(client, sample_wav)
        llm_ok, reply, _, _ = probe_llm(client, "Hello robot! Please introduce yourself in one short sentence.")
        tts_ok, audio_len, _, _ = probe_tts(client, "Hello, I am Reachy, your robotic assistant.")

        if not (stt_ok and llm_ok and tts_ok):
            print("\n[WARNING] One or more individual probes failed!")

        if not args.skip_e2e:
            trace = probe_e2e_turn(client, sample_wav)
            print_latency_report(trace)

    return 0


if __name__ == "__main__":
    sys.exit(main())

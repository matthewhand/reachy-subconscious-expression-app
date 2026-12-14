"""Connected services health & attempt status tracker.

Tracks real attempt status ('not_tried', 'failed', 'successful'), timestamps,
latencies, and provides probe utilities for connected services across the fleet.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

log = logging.getLogger("service_tracker")


@dataclass
class ServiceStatus:
    id: str
    name: str
    category: str
    endpoint: str
    details: str
    status: str = "not_tried"  # "not_tried", "successful", "failed"
    last_attempt_ts: Optional[float] = None
    time_since: str = "never"
    latency_ms: Optional[int] = None
    http_code: Optional[int] = None
    error: Optional[str] = None

    def update_time_since(self, now: float | None = None) -> None:
        if self.last_attempt_ts is None:
            self.time_since = "never"
            return
        now = now or time.time()
        diff = max(0.0, now - self.last_attempt_ts)
        if diff < 5:
            self.time_since = "just now"
        elif diff < 60:
            self.time_since = f"{int(diff)}s ago"
        elif diff < 3600:
            self.time_since = f"{int(diff // 60)}m ago"
        elif diff < 86400:
            self.time_since = f"{int(diff // 3600)}h ago"
        else:
            self.time_since = f"{int(diff // 86400)}d ago"


class ServiceTracker:
    _instance: Optional[ServiceTracker] = None

    def __init__(self) -> None:
        self._services: Dict[str, ServiceStatus] = {}
        self.reload_definitions()

    @classmethod
    def get(cls) -> ServiceTracker:
        if cls._instance is None:
            cls._instance = ServiceTracker()
        return cls._instance

    def reload_definitions(self) -> None:
        """Register only services that have a configured endpoint.

        LAN-only rows stay off the status page when their env is unset.
        The on-robot daemon is always listed (loopback / systemd).
        """
        wanted: list[str] = []

        def _url(*names: str) -> str:
            for name in names:
                v = (os.environ.get(name) or "").strip()
                if v:
                    return v
            return ""

        # 1. Network TTS
        from ..tts.engines import resolve_network_env, NETWORK_URL_ENV, NETWORK_MODEL_ENV
        tts_url = (resolve_network_env(NETWORK_URL_ENV) or "").strip() or _url("LOCAL_TTS_URL")
        from ..tts.network_config import normalize_tts_model
        tts_model = normalize_tts_model(resolve_network_env(NETWORK_MODEL_ENV))
        if tts_url:
            self._register(
                "network_tts",
                "Network TTS (Breeze)",
                "tts",
                tts_url,
                f"Model: {tts_model}",
            )
            wanted.append("network_tts")
        else:
            log.info("service_tracker: network_tts not configured; skip")

        # 2. Optional second AudioHub node
        audiohub_url = _url("REACHY_AUDIOHUB_URL")
        if audiohub_url:
            self._register(
                "audiohub_amd",
                "AudioHub Node",
                "tts",
                audiohub_url,
                "Model: breeze / pocket-tts",
            )
            wanted.append("audiohub_amd")

        # 3. Local STT
        from ..conversation import remote_stt
        from . import processing_scope as _ps
        stt_url = _url("LOCAL_STT_URL", "LOCAL_STT_PRIMARY")
        if not stt_url:
            lan = _ps.lan_base_url()
            if lan and (os.environ.get(_ps.LAN_STT_MODEL_ENV) or "").strip():
                stt_url = _ps.transcriptions_url(lan)
        if stt_url:
            stt_label = remote_stt.display_stt_label(remote_stt.primary_label())
            self._register(
                "local_stt",
                f"Speech-to-Text ({stt_label})",
                "stt",
                stt_url,
                f"{stt_label} endpoint",
            )
            wanted.append("local_stt")
        else:
            log.info("service_tracker: local_stt not configured; skip")

        # 4. LLM Backend / LiteLLM Proxy
        llm_url = _url("OPENAI_BASE_URL", "LOCAL_LLM_URL") or (_ps.lan_base_url() or "")
        llm_model = os.environ.get("LOCAL_LLM_MODEL") or os.environ.get("REACHY_LAN_LLM_MODEL") or ""
        if llm_url:
            self._register(
                "litellm_proxy",
                "LLM Proxy (LiteLLM)",
                "llm",
                llm_url,
                f"Model: {llm_model or 'configured'}",
            )
            wanted.append("litellm_proxy")
        else:
            log.info("service_tracker: litellm_proxy not configured; skip")

        # 5. Vision LLM
        v_url = _url("VISION_LLM_URL")
        if v_url:
            v_model = os.environ.get("VISION_LLM_MODEL", "auxiliary")
            v_enabled = os.environ.get("VISION_LLM_ENABLED", "off")
            self._register(
                "vision_llm",
                "Vision LLM (Guard DeepPass)",
                "vision",
                v_url,
                f"Model: {v_model} (Enabled: {v_enabled})",
            )
            wanted.append("vision_llm")
        else:
            log.info("service_tracker: vision_llm not configured; skip")

        # 6. Home Assistant
        ha_url = _url("HA_URL")
        if ha_url:
            self._register(
                "home_assistant",
                "Home Assistant (IoT)",
                "iot",
                ha_url,
                "REST API integration",
            )
            wanted.append("home_assistant")
        else:
            log.info("service_tracker: home_assistant not configured; skip")

        # 7. Primary Hermes Core MCP
        hermes_url = _url("HERMES_CORE_URL", "HERMES_URL")
        if hermes_url:
            self._register(
                "hermes_core",
                "Hermes Core MCP Toolbox",
                "agent",
                hermes_url,
                "10 MCP Servers Toolbox",
            )
            wanted.append("hermes_core")
        else:
            log.info("service_tracker: hermes_core not configured; skip")

        # 8. Secondary Hermes
        hermes_sec_url = _url("HERMES_SECONDARY_URL")
        if hermes_sec_url:
            self._register(
                "hermes_secondary",
                "Hermes Auxiliary Agent",
                "agent",
                hermes_sec_url,
                "DevOps / Auxiliary instance",
            )
            wanted.append("hermes_secondary")
        else:
            log.info("service_tracker: hermes_secondary not configured; skip")

        # 9. Hardware: Reachy Mini Daemon (always listed — on-robot)
        self._register(
            "reachy_daemon",
            "Reachy Mini Daemon",
            "hardware",
            "systemd:reachy-mini-daemon.service",
            "Motor controller & hardware abstraction layer",
        )
        wanted.append("reachy_daemon")

        for sid in list(self._services):
            if sid not in wanted:
                del self._services[sid]

    def _register(self, s_id: str, name: str, cat: str, endpoint: str, details: str) -> None:
        if s_id not in self._services:
            self._services[s_id] = ServiceStatus(
                id=s_id, name=name, category=cat, endpoint=endpoint, details=details
            )
        else:
            s = self._services[s_id]
            s.name = name
            s.category = cat
            s.endpoint = endpoint
            s.details = details

    def record_attempt(
        self,
        s_id: str,
        success: bool,
        latency_ms: Optional[int] = None,
        http_code: Optional[int] = None,
        error: Optional[str] = None,
    ) -> None:
        if s_id not in self._services:
            return
        s = self._services[s_id]
        s.last_attempt_ts = time.time()
        s.status = "successful" if success else "failed"
        s.latency_ms = latency_ms
        s.http_code = http_code
        s.error = error
        s.update_time_since()

    async def probe(self, s_id: str) -> ServiceStatus:
        if s_id not in self._services:
            raise KeyError(s_id)
        s = self._services[s_id]

        if s_id == "reachy_daemon":
            t0 = time.time()
            try:
                out = subprocess.check_output(
                    ["systemctl", "is-active", "reachy-mini-daemon.service"],
                    text=True,
                    timeout=2.0,
                ).strip()
                dt = int((time.time() - t0) * 1000)
                if out == "active":
                    self.record_attempt(s_id, True, latency_ms=dt)
                else:
                    self.record_attempt(s_id, False, latency_ms=dt, error=f"systemctl: {out}")
            except Exception as e:
                self.record_attempt(s_id, False, error=str(e))
            return s

        # HTTP services
        import httpx
        url = s.endpoint.strip()
        try:
            from . import processing_scope as _ps
            dest = _ps.classify_url(url)
            if dest == "cloud" and _ps.current() != "cloud":
                self.record_attempt(
                    s_id, False, error="blocked by processing scope",
                )
                return s
            stage = {
                "vision_llm": "vision",
                "litellm_proxy": "chat_llm",
                "network_tts": "tts",
                "audiohub_amd": "tts",
                "local_stt": "stt",
                "home_assistant": "mcp",
                "hermes_core": "mcp",
                "hermes_secondary": "mcp",
            }.get(s_id)
            if stage and not _ps.allows_url(stage, url):
                self.record_attempt(
                    s_id, False, error="blocked by processing scope",
                )
                return s
            if s_id == "vision_llm":
                details = s.details or ""
                model = ""
                if "Model:" in details:
                    model = details.split("Model:", 1)[1].split("(", 1)[0].strip()
                if model and not _ps.vision_request_allowed(url, model):
                    self.record_attempt(
                        s_id, False, error="blocked by processing scope",
                    )
                    return s
        except Exception:
            try:
                from .processing_scope import current as _scope_now
                if _scope_now() != "cloud":
                    self.record_attempt(
                        s_id, False, error="blocked by processing scope",
                    )
                    return s
            except Exception:
                self.record_attempt(
                    s_id, False, error="blocked by processing scope",
                )
                return s
        headers = {}
        if s_id == "local_stt":
            from ..conversation import remote_stt
            headers = remote_stt.lan_stt_headers()
        if "v1" in url:
            test_url = url.rstrip("/") + "/models"
        elif "8123" in url:
            test_url = url.rstrip("/") + "/api/"
            token = os.environ.get("HA_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token}"
        elif "8642" in url:
            test_url = url.rstrip("/") + "/health"
            key = os.environ.get("HERMES_CORE_API_KEY") or os.environ.get("HERMES_API_KEY")
            if key:
                headers["Authorization"] = f"Bearer {key}"
        else:
            test_url = url.rstrip("/") + "/health"

        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                r = await client.get(test_url, headers=headers)
                dt = int((time.time() - t0) * 1000)
                if r.status_code in (200, 201, 204, 301, 302, 307, 308):
                    self.record_attempt(s_id, True, latency_ms=dt, http_code=r.status_code)
                else:
                    self.record_attempt(
                        s_id,
                        False,
                        latency_ms=dt,
                        http_code=r.status_code,
                        error=f"HTTP {r.status_code}",
                    )
        except Exception as e:
            dt = int((time.time() - t0) * 1000)
            self.record_attempt(s_id, False, latency_ms=dt, error=f"{type(e).__name__}: {e}")
        return s

    async def probe_all(self) -> List[ServiceStatus]:
        tasks = [self.probe(sid) for sid in list(self._services.keys())]
        await asyncio.gather(*tasks, return_exceptions=True)
        return self.get_all()

    def get_service(self, s_id: str) -> Optional[ServiceStatus]:
        s = self._services.get(s_id)
        if s is not None:
            s.update_time_since()
        return s

    def reset_status(self) -> None:
        self._services.clear()
        self.reload_definitions()

    def get_all(self) -> List[ServiceStatus]:
        now = time.time()
        res = []
        for s in self._services.values():
            s.update_time_since(now)
            res.append(s)
        return res

    def get_summary(self) -> Dict[str, Any]:
        from ..behaviours import power as power_mod
        now = time.time()
        services = self.get_all()
        succ = sum(1 for s in services if s.status == "successful")
        fail = sum(1 for s in services if s.status == "failed")
        untried = sum(1 for s in services if s.status == "not_tried")

        power_info = {}
        try:
            st = power_mod.read_power_state()
            if isinstance(st, dict):
                power_info = st
            det = power_mod.default_detector().detect()
            if det is not None:
                power_info["source"] = det.value
                power_info["profile"] = asdict(power_mod.profile_for(det))
        except Exception:
            power_info = {"source": "unknown", "profile": {}}

        conv_backend = (os.environ.get("CONVERSATION_BACKEND") or "").strip().lower()
        if not conv_backend:
            try:
                from .provider_mode import desired_llm_backend
                conv_backend = (desired_llm_backend() or "").strip().lower()
            except Exception:
                pass
        if not conv_backend:
            conv_backend = (os.environ.get("BACKEND_PROVIDER") or "huggingface").strip().lower()

        is_local_stack = conv_backend in ("local", "local_pipeline")
        if is_local_stack:
            from ..conversation import remote_stt
            stt_label = remote_stt.display_stt_label(remote_stt.primary_label())
            fb_label = remote_stt.display_stt_label(remote_stt.fallback_label())
            stack_label = f"Local Pipeline ({stt_label} + LiteLLM + Breeze)"
            stack_desc = (
                f"{stt_label}, LiteLLM, Breeze TTS "
                f"(fallback {fb_label})"
            )
        else:
            stack_label = "Hugging Face Realtime"
            stack_desc = (
                "Hosted Hugging Face Realtime WebSocket stream (requires cloud credits)"
            )
        active_stack = {
            "backend": "local" if is_local_stack else conv_backend,
            "is_local": is_local_stack,
            "label": stack_label,
            "badge": "🏠 100% Local (LAN)" if is_local_stack else "☁️ Cloud (Hugging Face)",
            "description": stack_desc,
        }

        return {
            "total": len(services),
            "successful": succ,
            "failed": fail,
            "not_tried": untried,
            "power": power_info,
            "is_battery": power_info.get("source") == "battery",
            "active_stack": active_stack,
            "ts": now,
            "services": [asdict(s) for s in services],
        }

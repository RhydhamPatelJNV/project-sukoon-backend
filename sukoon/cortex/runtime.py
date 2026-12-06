"""
Project Sukoon — Cortex Shared llama.cpp Inference Runtime
Complying with SUK-ARCH-0001, SUK-ARCH-0003, and ADR-001.
One instance, single concurrency slot, shared model weights.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, Optional
import httpx
from sukoon.cortex.catalog import SpecialistRoleCard
from sukoon.cortex.schemas import (
    AgentStatus,
    CalibrationStatus,
    Finding,
    FindingKind,
    FindingSeverity,
    Recommendation,
    RecommendationAction,
    Uncertainty,
    UniversalAgentOutput,
)


class CortexRuntimeError(RuntimeError):
    """Structured non-secret error raised by CortexRuntime for API/UI mapping."""

    def __init__(self, code: str, message: str, http_status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _is_valid_api_key(val: str) -> bool:
    v = (val or "").strip()
    if not v:
        return False
    lower = v.lower()
    if lower.startswith("change-me") or lower in ("none", "null", "placeholder", "your-api-key"):
        return False
    return True


class CortexRuntime:
    """Manages inference requests to the shared Groq Cloud or local llama.cpp runtime."""

    def __init__(
        self,
        endpoint_url: str = "http://localhost:8088/v1",
        model_id: str = "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        timeout_seconds: float = 30.0,
        mock_mode: Optional[bool] = None,
        status_cache_ttl_seconds: float = 30.0,
    ) -> None:
        import os
        self.groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
        self._explicit_llama_endpoint = os.getenv("LLAMA_CPP_ENDPOINT", "").strip()
        if _is_valid_api_key(self.groq_api_key):
            self.endpoint_url = "https://api.groq.com/openai/v1"
            self.model_id = os.getenv("GROQ_MODEL_ID", "qwen/qwen3.8-27b").strip()
            self.provider_name = "Groq Cloud"
        else:
            self.groq_api_key = ""
            self.endpoint_url = (self._explicit_llama_endpoint or endpoint_url).rstrip("/")
            self.model_id = os.getenv("LLAMA_CPP_MODEL_ID", model_id).strip()
            self.provider_name = "Local Llama"
        self.timeout_seconds = timeout_seconds
        if mock_mode is not None:
            self.mock_mode = mock_mode
        else:
            self.mock_mode = os.getenv("LLAMA_CPP_MOCK_MODE", "false").lower() in ("true", "1")
        self._inference_lock = threading.Lock()  # Strictly enforces concurrency=1
        self._status_cache_ttl = status_cache_ttl_seconds
        self._cached_status: Optional[Dict[str, Any]] = None
        self._cached_status_at: float = 0.0

    @property
    def is_test_mock(self) -> bool:
        return bool(self.mock_mode)

    @property
    def is_available(self) -> bool:
        """True ONLY when genuine non-mock model inference is configured (mock mode does NOT count)."""
        if self.mock_mode:
            return False
        has_groq = _is_valid_api_key(self.groq_api_key)
        has_llama = bool(self._explicit_llama_endpoint)
        return has_groq or has_llama

    def check_connectivity(self, force: bool = False, timeout_seconds: float = 5.0) -> Dict[str, Any]:
        """
        Probes the configured Cortex provider and returns a non-secret status dict.
        Cached for status_cache_ttl_seconds unless force=True.
        """
        now_mono = time.monotonic()
        if not force and self._cached_status is not None and (now_mono - self._cached_status_at) < self._status_cache_ttl:
            return dict(self._cached_status)

        checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        if self.mock_mode:
            res = {
                "status": "MOCK_MODE",
                "connected": False,
                "is_mock": True,
                "provider": "Mock Runtime",
                "model_id": self.model_id,
                "reason": "LLAMA_CPP_MOCK_MODE is enabled (simulated responses only; not a live provider).",
                "checked_at_utc": checked_at,
            }
        elif not self.is_available:
            res = {
                "status": "UNCONFIGURED",
                "connected": False,
                "is_mock": False,
                "provider": "None",
                "model_id": self.model_id,
                "reason": "No Cortex provider configured on server (set GROQ_API_KEY or LLAMA_CPP_ENDPOINT).",
                "checked_at_utc": checked_at,
            }
        elif _is_valid_api_key(self.groq_api_key):
            try:
                with httpx.Client(timeout=timeout_seconds) as client:
                    resp = client.get(
                        f"{self.endpoint_url}/models",
                        headers={"Authorization": f"Bearer {self.groq_api_key}"},
                    )
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except Exception:
                        data = None
                    raw_models = data.get("data") if isinstance(data, dict) else None
                    if not isinstance(raw_models, list) or len(raw_models) == 0:
                        res = {
                            "status": "UNAVAILABLE",
                            "connected": False,
                            "is_mock": False,
                            "provider": "Groq Cloud",
                            "model_id": self.model_id,
                            "reason": "Groq Cloud model-list response was empty or malformed.",
                            "checked_at_utc": checked_at,
                        }
                    else:
                        model_ids = [
                            m.get("id")
                            for m in raw_models
                            if isinstance(m, dict) and isinstance(m.get("id"), str) and m.get("id").strip()
                        ]
                        if not model_ids:
                            res = {
                                "status": "UNAVAILABLE",
                                "connected": False,
                                "is_mock": False,
                                "provider": "Groq Cloud",
                                "model_id": self.model_id,
                                "reason": "Groq Cloud model-list contained no valid model IDs.",
                                "checked_at_utc": checked_at,
                            }
                        elif self.model_id not in model_ids:
                            res = {
                                "status": "MODEL_UNSUPPORTED",
                                "connected": False,
                                "is_mock": False,
                                "provider": "Groq Cloud",
                                "model_id": self.model_id,
                                "reason": f"Configured GROQ_MODEL_ID '{self.model_id}' is not available on this Groq account.",
                                "checked_at_utc": checked_at,
                            }
                        else:
                            res = {
                                "status": "CONNECTED",
                                "connected": True,
                                "is_mock": False,
                                "provider": "Groq Cloud",
                                "model_id": self.model_id,
                                "reason": "Groq Cloud authenticated and model verified.",
                                "checked_at_utc": checked_at,
                            }
                elif resp.status_code in (401, 403):
                    res = {
                        "status": "AUTH_FAILED",
                        "connected": False,
                        "is_mock": False,
                        "provider": "Groq Cloud",
                        "model_id": self.model_id,
                        "reason": "Groq Cloud authentication failed (verify server GROQ_API_KEY).",
                        "checked_at_utc": checked_at,
                    }
                else:
                    res = {
                        "status": "UNAVAILABLE",
                        "connected": False,
                        "is_mock": False,
                        "provider": "Groq Cloud",
                        "model_id": self.model_id,
                        "reason": f"Groq Cloud health probe returned HTTP {resp.status_code}.",
                        "checked_at_utc": checked_at,
                    }
            except httpx.TimeoutException:
                res = {
                    "status": "TIMEOUT",
                    "connected": False,
                    "is_mock": False,
                    "provider": "Groq Cloud",
                    "model_id": self.model_id,
                    "reason": "Groq Cloud connectivity check timed out.",
                    "checked_at_utc": checked_at,
                }
            except Exception:
                res = {
                    "status": "UNAVAILABLE",
                    "connected": False,
                    "is_mock": False,
                    "provider": "Groq Cloud",
                    "model_id": self.model_id,
                    "reason": "Unable to reach Groq Cloud inference endpoint.",
                    "checked_at_utc": checked_at,
                }
        else:
            health_url = self.endpoint_url.replace("/v1", "").rstrip("/") + "/health"
            try:
                with httpx.Client(timeout=timeout_seconds) as client:
                    resp = client.get(health_url)
                if resp.status_code == 200:
                    res = {
                        "status": "CONNECTED",
                        "connected": True,
                        "is_mock": False,
                        "provider": "Local Llama",
                        "model_id": self.model_id,
                        "reason": "Local llama.cpp runtime is healthy.",
                        "checked_at_utc": checked_at,
                    }
                else:
                    res = {
                        "status": "UNAVAILABLE",
                        "connected": False,
                        "is_mock": False,
                        "provider": "Local Llama",
                        "model_id": self.model_id,
                        "reason": f"Local llama.cpp health probe returned HTTP {resp.status_code}.",
                        "checked_at_utc": checked_at,
                    }
            except httpx.TimeoutException:
                res = {
                    "status": "TIMEOUT",
                    "connected": False,
                    "is_mock": False,
                    "provider": "Local Llama",
                    "model_id": self.model_id,
                    "reason": "Local llama.cpp health probe timed out.",
                    "checked_at_utc": checked_at,
                }
            except Exception:
                res = {
                    "status": "UNAVAILABLE",
                    "connected": False,
                    "is_mock": False,
                    "provider": "Local Llama",
                    "model_id": self.model_id,
                    "reason": "Local llama.cpp runtime is unreachable.",
                    "checked_at_utc": checked_at,
                }

        self._cached_status = dict(res)
        self._cached_status_at = now_mono
        return res

    def chat(
        self,
        prompt: str,
        system_prompt: str = "You are Project Sukoon Quantitative Risk & Market Specialist. Respond in 1-2 concise sentences.",
        max_tokens: int = 120,
        temperature: float = 0.2,
    ) -> Dict[str, Any]:
        """Executes a single-turn specialist chat request through the configured Cortex provider."""
        bounded_tokens = min(max(1, int(max_tokens or 120)), 250)
        start_time = time.monotonic()

        if self.mock_mode:
            return {
                "status": "MOCK_ONLY",
                "provider": "Mock Runtime",
                "model_id": self.model_id,
                "is_mock": True,
                "prompt": prompt,
                "response": "[MOCK_MODE] Simulated specialist response (no live Cortex provider connected).",
                "tokens_used": 0,
                "latency_ms": int((time.monotonic() - start_time) * 1000),
            }

        if not self.is_available:
            raise CortexRuntimeError(
                "UNCONFIGURED",
                "Cortex inference is not configured on the server (set GROQ_API_KEY or LLAMA_CPP_ENDPOINT).",
                http_status=503,
            )

        acquired = self._inference_lock.acquire(timeout=self.timeout_seconds)
        if not acquired:
            raise CortexRuntimeError(
                "QUEUE_TIMEOUT",
                "Cortex inference slot is busy; please retry shortly.",
                http_status=504,
            )

        try:
            headers: Dict[str, str] = {}
            if _is_valid_api_key(self.groq_api_key):
                headers["Authorization"] = f"Bearer {self.groq_api_key}"

            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(
                    f"{self.endpoint_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": self.model_id,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": prompt},
                        ],
                        "max_tokens": bounded_tokens,
                        "temperature": temperature,
                    },
                )

            if resp.status_code in (401, 403):
                self._cached_status = None
                raise CortexRuntimeError(
                    "AUTH_FAILED",
                    "Cortex provider authentication failed (verify server GROQ_API_KEY).",
                    http_status=502,
                )
            if resp.status_code in (400, 404):
                self._cached_status = None
                raise CortexRuntimeError(
                    "MODEL_UNSUPPORTED",
                    f"Cortex provider rejected model '{self.model_id}' or request parameters.",
                    http_status=502,
                )
            if resp.status_code == 429:
                raise CortexRuntimeError(
                    "RATE_LIMITED",
                    "Cortex provider rate limit reached; please wait before retrying.",
                    http_status=429,
                )
            if resp.status_code != 200:
                raise CortexRuntimeError(
                    "PROVIDER_ERROR",
                    f"Cortex provider returned HTTP {resp.status_code}.",
                    http_status=502,
                )

            try:
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise ValueError("Non-string message content")
            except Exception as exc:
                raise CortexRuntimeError(
                    "MALFORMED_RESPONSE",
                    "Cortex provider returned an unexpected response format.",
                    http_status=502,
                ) from exc

            tokens = data.get("usage", {}).get("total_tokens", 0)
            return {
                "status": "SUCCESS",
                "provider": self.provider_name,
                "model_id": self.model_id,
                "is_mock": False,
                "prompt": prompt,
                "response": content.strip(),
                "tokens_used": int(tokens or 0),
                "latency_ms": int((time.monotonic() - start_time) * 1000),
            }
        except CortexRuntimeError:
            raise
        except httpx.TimeoutException as exc:
            self._cached_status = None
            raise CortexRuntimeError(
                "TIMEOUT",
                "Cortex inference request timed out.",
                http_status=504,
            ) from exc
        except Exception as exc:
            self._cached_status = None
            raise CortexRuntimeError(
                "UNAVAILABLE",
                "Cortex inference request failed safely (provider unreachable).",
                http_status=502,
            ) from exc
        finally:
            self._inference_lock.release()

    def execute_specialist_task(
        self,
        role: SpecialistRoleCard,
        task_id: str,
        input_data: Dict[str, Any],
        input_event_ids: Optional[list[str]] = None
    ) -> UniversalAgentOutput:
        """Executes a specialist task through the shared runtime."""
        started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        input_ids = input_event_ids or []

        # Acquire single concurrency slot
        acquired = self._inference_lock.acquire(timeout=self.timeout_seconds)
        if not acquired:
            completed_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return UniversalAgentOutput(
                agent_id=role.role_id,
                task_id=task_id,
                status=AgentStatus.FAILED,
                started_at_utc=started_utc,
                completed_at_utc=completed_utc,
                input_event_ids=input_ids,
                evidence_refs=[],
                findings=[],
                limitations=["Inference runtime concurrency queue timed out."],
                uncertainty=Uncertainty(
                    description="Execution failed due to queue congestion",
                    calibration_status=CalibrationStatus.NOT_APPLICABLE
                ),
                recommendation=Recommendation(
                    action=RecommendationAction.REQUEST_MORE_DATA,
                    rationale="Inference slot busy. Reschedule when queue clears."
                ),
                metrics={"latency_ms": int(self.timeout_seconds * 1000)},
                errors=["QUEUE_TIMEOUT"]
            )

        start_time = time.monotonic()
        try:
            if self.mock_mode:
                # Deterministic simulated response
                time.sleep(0.01)  # Minimal latency simulation
                completed_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                latency_ms = int((time.monotonic() - start_time) * 1000)

                return UniversalAgentOutput(
                    agent_id=role.role_id,
                    task_id=task_id,
                    status=AgentStatus.COMPLETED,
                    started_at_utc=started_utc,
                    completed_at_utc=completed_utc,
                    input_event_ids=input_ids,
                    evidence_refs=[f"ev-{task_id[:8]}"],
                    findings=[
                        Finding(
                            claim=f"Analyzed {role.primary_task} successfully within boundary: {role.hard_boundary}",
                            kind=FindingKind.CALCULATION if role.role_type == "DETERMINISTIC" else FindingKind.OBSERVATION,
                            support_refs=[f"ev-{task_id[:8]}"],
                            counterevidence_refs=[],
                            severity=FindingSeverity.INFO
                        )
                    ],
                    limitations=[role.hard_boundary],
                    uncertainty=Uncertainty(
                        description="Deterministic analysis with zero model hallucination" if role.role_type == "DETERMINISTIC" else "Advisory specialist output from shared llama.cpp weights",
                        calibration_status=CalibrationStatus.CALIBRATED if role.role_type == "DETERMINISTIC" else CalibrationStatus.NOT_CALIBRATED
                    ),
                    recommendation=Recommendation(
                        action=RecommendationAction.NONE,
                        rationale=f"{role.primary_task} completed within normal parameters."
                    ),
                    metrics={"latency_ms": latency_ms, "tokens_used": 128},
                    errors=[],
                    model_runtime_id="MOCK_ONLY",
                    model_id=self.model_id
                )
            else:
                # Live HTTP call to llama.cpp or Groq OpenAI-compatible endpoint
                headers = {}
                if self.groq_api_key:
                    headers["Authorization"] = f"Bearer {self.groq_api_key}"

                with httpx.Client(timeout=self.timeout_seconds) as client:
                    resp = client.post(
                        f"{self.endpoint_url}/chat/completions",
                        headers=headers,
                        json={
                            "model": self.model_id,
                            "messages": [
                                {"role": "system", "content": role.prompt},
                                {"role": "user", "content": json.dumps(input_data)}
                            ],
                            "max_tokens": 512,
                            "temperature": 0.2
                        }
                    )
                    resp.raise_for_status()
                    body = resp.json()
                    content = body["choices"][0]["message"]["content"].strip()
                    completed_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    latency_ms = int((time.monotonic() - start_time) * 1000)

                    return UniversalAgentOutput(
                        agent_id=role.role_id,
                        task_id=task_id,
                        status=AgentStatus.COMPLETED,
                        started_at_utc=started_utc,
                        completed_at_utc=completed_utc,
                        input_event_ids=input_ids,
                        evidence_refs=[],
                        findings=[
                            Finding(
                                claim=content[:500] if content else f"Evaluated {role.primary_task}",
                                kind=FindingKind.OBSERVATION,
                                support_refs=[],
                                counterevidence_refs=[],
                                severity=FindingSeverity.INFO
                            )
                        ],
                        limitations=[role.hard_boundary],
                        uncertainty=Uncertainty(
                            description="Live LLM inference",
                            calibration_status=CalibrationStatus.NOT_CALIBRATED
                        ),
                        recommendation=Recommendation(
                            action=RecommendationAction.NONE,
                            rationale=content[:240] if content else "Completed"
                        ),
                        metrics={"latency_ms": latency_ms},
                        model_runtime_id="groq-cloud" if self.groq_api_key else "llama.cpp-live",
                        model_id=self.model_id
                    )
        except Exception as exc:
            completed_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            latency_ms = int((time.monotonic() - start_time) * 1000)
            return UniversalAgentOutput(
                agent_id=role.role_id,
                task_id=task_id,
                status=AgentStatus.FAILED,
                started_at_utc=started_utc,
                completed_at_utc=completed_utc,
                input_event_ids=input_ids,
                evidence_refs=[],
                findings=[],
                limitations=[role.hard_boundary],
                uncertainty=Uncertainty(
                    description="Model inference unavailable or failed",
                    calibration_status=CalibrationStatus.NOT_APPLICABLE,
                ),
                recommendation=Recommendation(
                    action=RecommendationAction.REQUEST_MORE_DATA,
                    rationale=f"Inference failed: {exc}",
                ),
                metrics={"latency_ms": latency_ms},
                errors=[f"MODEL_UNAVAILABLE: {exc}"],
            )
        finally:
            self._inference_lock.release()

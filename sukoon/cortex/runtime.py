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


class CortexRuntime:
    """Manages inference requests to the shared local llama.cpp runtime."""

    def __init__(
        self,
        endpoint_url: str = "http://localhost:8088/v1",
        model_id: str = "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        timeout_seconds: float = 30.0,
        mock_mode: Optional[bool] = None
    ) -> None:
        import os
        self.groq_api_key = os.getenv("GROQ_API_KEY", "")
        if self.groq_api_key:
            self.endpoint_url = "https://api.groq.com/openai/v1"
            self.model_id = os.getenv("GROQ_MODEL_ID", "qwen/qwen3.8-27b")
        else:
            self.endpoint_url = os.getenv("LLAMA_CPP_ENDPOINT", endpoint_url)
            self.model_id = os.getenv("LLAMA_CPP_MODEL_ID", model_id)
        self.timeout_seconds = timeout_seconds
        if mock_mode is not None:
            self.mock_mode = mock_mode
        else:
            self.mock_mode = os.getenv("LLAMA_CPP_MOCK_MODE", "false").lower() in ("true", "1")
        self._inference_lock = threading.Lock()  # Strictly enforces concurrency=1

    @property
    def is_test_mock(self) -> bool:
        return bool(self.mock_mode)

    @property
    def is_available(self) -> bool:
        """True ONLY when genuine non-mock model inference is configured (mock mode does NOT count)."""
        import os
        if self.mock_mode:
            return False
        has_groq = bool(self.groq_api_key and not self.groq_api_key.startswith("change-me"))
        has_llama = bool(os.getenv("LLAMA_CPP_ENDPOINT", "").strip())
        return has_groq or has_llama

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

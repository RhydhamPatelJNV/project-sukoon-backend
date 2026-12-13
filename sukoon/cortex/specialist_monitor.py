"""
Project Sukoon — Specialist Intelligence & Monitoring (SUK-CRTX-0001)
Tracks real-time cognitive state, task execution, and genuine telemetry for all 100 specialist roles.
Eliminates all random mock thoughts and fabricated token counters (Section 7.2 & 28.2).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from sukoon.cortex.catalog import SPECIALIST_CATALOGUE


class SpecialistMonitor:
    """
    Truthful, evidence-based specialist monitoring system (Section 7.2 & 28.2).
    Tracks real tasks, genuine execution outcomes, verified token usage, and honest standby states.
    Never uses randomized activity or artificial progress generators.
    """

    def __init__(self) -> None:
        self._specialist_states: Dict[str, Dict[str, Any]] = {}
        self._init_truthful_states()

    def _init_truthful_states(self) -> None:
        """Initializes all 100 specialist roles in registered STANDBY state with zero fabricated metrics."""
        for role_id, role in SPECIALIST_CATALOGUE.items():
            self._specialist_states[role_id] = {
                "specialist_id": role_id,
                "role_id": role_id,
                "group_id": role.group_id,
                "responsibility": role.primary_task,
                "primary_task": role.primary_task,
                "role_type": role.role_type,
                "hard_boundary": role.hard_boundary,
                "inputs": role.inputs,
                "required_output": role.required_output,
                "prompt": role.prompt,
                "status": "REGISTERED_IDLE",
                "cognitive_state": "STANDBY",  # Honest initial state: registered and waiting for task
                "assigned_task": None,
                "last_execution_id": None,
                "heartbeat_at_utc": None,
                "latest_event_summary": None,
                "evidence_source": None,
                "current_thought": None,
                "thought_history": [],
                "tokens_processed": 0,
                "execution_count": 0,
                "success_count": 0,
                "failure_count": 0,
                "last_active_utc": None
            }

    def record_task_queued(self, role_id: str, task_id: str, task_description: str) -> None:
        """Records an actual task queued for this specialist."""
        role_clean = role_id.upper()
        if role_clean in self._specialist_states:
            spec = self._specialist_states[role_clean]
            now_str = datetime.now(timezone.utc).isoformat()
            spec["status"] = "QUEUED"
            spec["cognitive_state"] = "QUEUED"
            spec["assigned_task"] = task_description
            spec["last_execution_id"] = task_id
            spec["heartbeat_at_utc"] = now_str
            spec["latest_event_summary"] = f"Queued: {task_description}"
            spec["evidence_source"] = f"specialist_monitor:{task_id}"
            spec["current_thought"] = spec["latest_event_summary"]

    def record_task_started(self, role_id: str, task_id: str) -> None:
        """Records genuine task execution start."""
        role_clean = role_id.upper()
        if role_clean in self._specialist_states:
            spec = self._specialist_states[role_clean]
            now_str = datetime.now(timezone.utc).isoformat()
            spec["status"] = "RUNNING"
            spec["cognitive_state"] = "RUNNING"
            spec["last_active_utc"] = now_str
            spec["heartbeat_at_utc"] = now_str
            spec["latest_event_summary"] = f"Running task {task_id}"
            spec["evidence_source"] = f"specialist_monitor:{task_id}"
            spec["current_thought"] = spec["latest_event_summary"]

    def record_task_completed(
        self,
        role_id: str,
        task_id: str,
        output_summary: str,
        tokens_used: int = 0,
        latency_ms: float = 0.0
    ) -> None:
        """Records genuine task completion with actual verified output and real token count."""
        role_clean = role_id.upper()
        if role_clean in self._specialist_states:
            spec = self._specialist_states[role_clean]
            now_str = datetime.now(timezone.utc).isoformat()
            spec["status"] = "COMPLETED"
            spec["cognitive_state"] = "COMPLETED"
            spec["latest_event_summary"] = output_summary
            spec["evidence_source"] = f"specialist_monitor:{task_id}"
            spec["heartbeat_at_utc"] = now_str
            spec["current_thought"] = output_summary
            spec["tokens_processed"] += max(0, tokens_used)
            spec["execution_count"] += 1
            spec["success_count"] += 1
            spec["last_active_utc"] = now_str

            entry = {
                "task_id": task_id,
                "thought": output_summary,
                "timestamp_utc": now_str,
                "tokens_used": tokens_used,
                "latency_ms": latency_ms,
                "status": "SUCCESS"
            }
            spec["thought_history"].append(entry)
            if len(spec["thought_history"]) > 50:
                spec["thought_history"].pop(0)

    def record_task_failed(self, role_id: str, task_id: str, error_message: str) -> None:
        """Records genuine task failure."""
        role_clean = role_id.upper()
        if role_clean in self._specialist_states:
            spec = self._specialist_states[role_clean]
            now_str = datetime.now(timezone.utc).isoformat()
            spec["cognitive_state"] = "FAILED"
            spec["current_thought"] = f"Task failed: {error_message}"
            spec["execution_count"] += 1
            spec["failure_count"] += 1
            spec["last_active_utc"] = now_str

            entry = {
                "task_id": task_id,
                "thought": f"Error: {error_message}",
                "timestamp_utc": now_str,
                "status": "FAILED"
            }
            spec["thought_history"].append(entry)
            if len(spec["thought_history"]) > 50:
                spec["thought_history"].pop(0)

    def update_thoughts_cycle(self) -> None:
        """
        No-op compatibility method.
        Eliminates random thought injection (Section 7.2 & 28.2).
        Specialist states are updated exclusively by genuine task executions.
        """
        pass

    def get_all_specialists(self, group_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all specialists enriched with actual execution metrics and honest states."""
        results = list(self._specialist_states.values())
        if group_id and group_id.upper() != "ALL":
            results = [s for s in results if s["group_id"] == group_id.upper()]
        return results

    def get_specialist_detail(self, role_id: str) -> Optional[Dict[str, Any]]:
        return self._specialist_states.get(role_id.upper())

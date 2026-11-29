"""
Project Sukoon — Incident Classifier & Safe Mode Manager (SUK-OPS-0001)
Classifies P0/P1/P2 incidents, orchestrates automatic safe mode entry,
and durably persists operational flags across application restarts (Section 24.1 & 28.6).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from sukoon.guardian.kill_switch import KillSwitchController
from sukoon.ops.telegram import TelegramAlertDispatcher


class IncidentClass(str, Enum):
    P0 = "P0"  # Critical: Unauthorized order, Guardian bypass, credential leak
    P1 = "P1"  # Serious: Stale feed, broker disconnect, DB disk > 90%
    P2 = "P2"  # Warning: Specialist worker failure, non-critical degraded feed


class SystemStateManager:
    """
    Durable operational state store (Section 24.1 & 28.6).
    Guarantees that PAUSE and SAFE_MODE flags persist across process restarts,
    container rebuilds, and multiple uvicorn worker processes.
    """

    def __init__(
        self,
        persistence_path: Optional[str] = "data/system_state.json",
        ledger: Optional[Any] = None,
    ) -> None:
        self.persistence_path = persistence_path
        self.ledger = ledger
        self._state: Dict[str, Any] = {
            "is_paused": False,
            "pause_reason": None,
            "paused_by": None,
            "paused_at_utc": None,
            "safe_mode": False,
            "safe_mode_reason": None,
            "safe_mode_triggered_by": None,
            "safe_mode_at_utc": None,
            "environment": os.getenv("SUKOON_ENV", "PAPER"),
            "boot_time_utc": datetime.now(timezone.utc).isoformat()
        }
        if self.ledger is not None:
            if self.persistence_path and os.path.exists(self.persistence_path):
                self.ledger.migrate_legacy_json_if_empty(system_state_json_path=self.persistence_path)
            self._load_from_db()
        elif self.persistence_path:
            self._load_from_disk()

    @property
    def is_paused(self) -> bool:
        return bool(self._state.get("is_paused", False))

    @property
    def safe_mode(self) -> bool:
        return bool(self._state.get("safe_mode", False))

    @property
    def environment(self) -> str:
        return str(self._state.get("environment", "PAPER"))

    def to_dict(self) -> Dict[str, Any]:
        return dict(self._state)

    def pause(self, reason: str, authorized_by: str) -> None:
        now_str = datetime.now(timezone.utc).isoformat()
        self._state["is_paused"] = True
        self._state["pause_reason"] = reason
        self._state["paused_by"] = authorized_by
        self._state["paused_at_utc"] = now_str
        self._save_to_disk()

    def resume(self) -> None:
        self._state["is_paused"] = False
        self._state["pause_reason"] = None
        self._state["paused_by"] = None
        self._state["paused_at_utc"] = None
        self._save_to_disk()

    def engage_safe_mode(self, reason: str, triggered_by: str) -> None:
        now_str = datetime.now(timezone.utc).isoformat()
        self._state["safe_mode"] = True
        self._state["safe_mode_reason"] = reason
        self._state["safe_mode_triggered_by"] = triggered_by
        self._state["safe_mode_at_utc"] = now_str
        self._save_to_disk()

    def clear_safe_mode(self) -> None:
        self._state["safe_mode"] = False
        self._state["safe_mode_reason"] = None
        self._state["safe_mode_triggered_by"] = None
        self._state["safe_mode_at_utc"] = None
        self._save_to_disk()

    def _load_from_db(self) -> None:
        if not self.ledger:
            return
        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and getattr(self.ledger, "convex", None) is not None:
            row = self.ledger.convex.query("sukoon:getSystemControlState", {})
            if row:
                self._state["is_paused"] = bool(row.get("is_paused", False))
                self._state["pause_reason"] = row.get("pause_reason") or None
                self._state["safe_mode"] = bool(row.get("safe_mode", False))
                self._state["safe_mode_reason"] = row.get("safe_mode_reason") or None
                self._state["environment"] = row.get("environment") or self._state["environment"]
                self._state["boot_time_utc"] = datetime.now(timezone.utc).isoformat()
            return
        conn = self.ledger._get_connection()
        try:
            row = conn.execute(
                "SELECT payload_json FROM system_control_state WHERE state_key = 'system_state'"
            ).fetchone()
            if row:
                saved = json.loads(row[0])
                self._state.update(saved)
                self._state["boot_time_utc"] = datetime.now(timezone.utc).isoformat()
        except Exception as e:
            print(f"[SystemStateManager] Notice: Failed to load state from DB ({e})")
        finally:
            if self.ledger._shared_conn is None:
                conn.close()

    def _load_from_disk(self) -> None:
        if not self.persistence_path or not os.path.exists(self.persistence_path):
            return
        try:
            with open(self.persistence_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self._state.update(saved)
            self._state["boot_time_utc"] = datetime.now(timezone.utc).isoformat()
        except Exception as e:
            print(f"[SystemStateManager] Notice: Failed to load state from disk ({e})")

    def _save_to_disk(self) -> None:
        if self.ledger is not None:
            now_str = datetime.now(timezone.utc).isoformat()
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and getattr(self.ledger, "convex", None) is not None:
                self.ledger.convex.mutation(
                    "sukoon:saveSystemControlState",
                    {
                        "is_paused": bool(self._state.get("is_paused", False)),
                        "pause_reason": str(self._state.get("pause_reason") or ""),
                        "safe_mode": bool(self._state.get("safe_mode", False)),
                        "safe_mode_reason": str(self._state.get("safe_mode_reason") or ""),
                        "environment": str(self._state.get("environment") or "PAPER"),
                        "updated_at_utc": now_str,
                        "updated_by": str(self._state.get("safe_mode_triggered_by") or self._state.get("paused_by") or "system"),
                    },
                )
                return
            try:
                with self.ledger.begin_immediate() as conn:
                    conn.execute(
                        """
                        INSERT INTO system_control_state (state_key, payload_json, updated_at_utc)
                        VALUES ('system_state', ?, ?)
                        ON CONFLICT(state_key) DO UPDATE SET
                            payload_json = excluded.payload_json,
                            updated_at_utc = excluded.updated_at_utc
                        """,
                        (json.dumps(self._state, sort_keys=True), now_str),
                    )
            except Exception as e:
                print(f"[SystemStateManager] Warning: Failed to persist operational state to DB ({e})")
        if not self.persistence_path:
            return
        try:
            os.makedirs(os.path.dirname(self.persistence_path), exist_ok=True)
            tmp = self.persistence_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f, indent=2)
            os.replace(tmp, self.persistence_path)
        except Exception as e:
            print(f"[SystemStateManager] Warning: Failed to persist operational state ({e})")


class SafeModeManager:
    """Orchestrates fail-safe protection across the platform."""

    def __init__(
        self,
        kill_switch: KillSwitchController,
        alert_dispatcher: TelegramAlertDispatcher,
        state_mgr: Optional[SystemStateManager] = None
    ) -> None:
        self.kill_switch = kill_switch
        self.alert_dispatcher = alert_dispatcher
        self.state_mgr = state_mgr or SystemStateManager()
        self.active_incidents: List[Dict[str, str]] = []

    def handle_incident(self, incident_class: IncidentClass, title: str, details: str) -> None:
        record = {
            "severity": incident_class.value,
            "title": title,
            "details": details
        }
        self.active_incidents.append(record)

        # Trigger immediate protective actions
        if incident_class == IncidentClass.P0:
            self.kill_switch.engage(f"P0 Critical Incident: {title}", triggered_by="SAFE_MODE_MANAGER")
            self.state_mgr.engage_safe_mode(reason=title, triggered_by="SAFE_MODE_MANAGER")
            self.alert_dispatcher.dispatch(
                severity="P0_CRITICAL",
                title=f"🚨 P0 EMERGENCY: {title}",
                body=f"Trading entries halted immediately. Details: {details}"
            )
        elif incident_class == IncidentClass.P1:
            self.kill_switch.engage(f"P1 Infrastructure Alert: {title}", triggered_by="SAFE_MODE_MANAGER")
            self.state_mgr.engage_safe_mode(reason=title, triggered_by="SAFE_MODE_MANAGER")
            self.alert_dispatcher.dispatch(
                severity="P1_ERROR",
                title=f"⚠️ P1 SAFE MODE: {title}",
                body=f"Strategies suspended. Reconciliation required. Details: {details}"
            )
        else:
            self.alert_dispatcher.dispatch(
                severity="P2_WARNING",
                title=f"ℹ️ P2 Warning: {title}",
                body=details
            )

"""
Project Sukoon — Authoritative Execution Control & Readiness Gate (Sections 2, 6, 7)
Single deterministic interlock combining global pause, Guardian kill-switch,
startup recovery, fresh broker reconciliation, independent secret validation,
and atomic concurrency-safe submission locking.
"""
from __future__ import annotations

import hmac
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sukoon.core.events import EventEnvelope, EventType
from sukoon.core.ledger import EventLedger
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.paper_adapter import PaperPortfolio


def is_placeholder_secret(val: Optional[str]) -> bool:
    if not val:
        return True
    v = val.strip()
    return len(v) < 16 or v.startswith("change-me") or v.startswith("DEV_TEST_")


@dataclass(frozen=True)
class ReadinessResult:
    environment: str
    deployment_classification: str
    ready: bool
    execution_allowed: bool
    checks: Dict[str, str]
    blocking_reasons: List[str]
    evaluated_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ExecutionReadinessGate:
    """Evaluates real dependency, secret, reconciliation, and operational readiness (Section 6)."""

    def __init__(
        self,
        state_mgr: SystemStateManager,
        portfolio: PaperPortfolio,
        guardian: SukoonGuardianEngine,
        ledger: EventLedger,
        telegram: TelegramAlertDispatcher,
        deploy_classifier: Callable[[], str],
    ) -> None:
        self.state_mgr = state_mgr
        self.portfolio = portfolio
        self.guardian = guardian
        self.ledger = ledger
        self.telegram = telegram
        self.deploy_classifier = deploy_classifier
        self.startup_recovery_completed: bool = False
        self.telegram_startup_verified: bool = False

    def evaluate(self, ignore_pause: bool = False) -> ReadinessResult:
        deploy_env = self.deploy_classifier()
        checks: Dict[str, str] = {}
        reasons: List[str] = []

        # 1. Independent Operator & Guardian Secrets (Section 7.2 & 7.3)
        op_key = os.getenv("SUKOON_OPERATOR_API_KEY", "").strip()
        guard_key = os.getenv("SUKOON_GUARDIAN_SECRET_KEY", "").strip()

        if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
            if is_placeholder_secret(op_key):
                checks["operator_auth"] = "FAIL"
                reasons.append(f"SUKOON_OPERATOR_API_KEY missing or insecure in {deploy_env}")
            else:
                checks["operator_auth"] = "PASS"

            if is_placeholder_secret(guard_key) or len(guard_key) < 32:
                checks["guardian_secret"] = "FAIL"
                reasons.append(f"SUKOON_GUARDIAN_SECRET_KEY missing or <32 chars in {deploy_env}")
            elif op_key and hmac.compare_digest(op_key, guard_key):
                checks["guardian_secret"] = "FAIL"
                reasons.append("SUKOON_OPERATOR_API_KEY and SUKOON_GUARDIAN_SECRET_KEY must be independent")
            else:
                checks["guardian_secret"] = "PASS"
        else:
            if op_key and guard_key and hmac.compare_digest(op_key, guard_key):
                checks["guardian_secret"] = "FAIL"
                reasons.append("Operator and Guardian secrets must not be equal")
            else:
                checks["operator_auth"] = "PASS"
                checks["guardian_secret"] = "PASS"

        # 2. Ledger Integrity
        try:
            integ = self.ledger.verify_integrity()
            if integ.get("intact"):
                checks["ledger_recovery"] = "PASS"
            else:
                checks["ledger_recovery"] = "FAIL"
                reasons.append(f"Event ledger integrity failure: {integ.get('corrupted_event_ids')}")
        except Exception as e:
            checks["ledger_recovery"] = "FAIL"
            reasons.append(f"Ledger check error: {e}")

        # 3. Broker Connection, Paper Identity & Reconciliation
        if self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
            broker = self.portfolio.alpaca_broker
            if not broker or not broker.is_paper_endpoint:
                checks["paper_account_identity"] = "FAIL"
                checks["broker_connection"] = "FAIL"
                reasons.append("Broker endpoint is not Alpaca Paper API")
            else:
                checks["paper_account_identity"] = "PASS"
                checks["broker_connection"] = "PASS"

            rec = self.portfolio.last_reconciliation_report
            if rec is None or not rec.is_synchronized:
                checks["reconciliation"] = "FAIL"
                reasons.append("Broker reconciliation missing or failed")
            else:
                checks["reconciliation"] = "PASS"
        else:
            checks["paper_account_identity"] = "OFFLINE_SIM"
            checks["broker_connection"] = "OFFLINE_SIM"
            checks["reconciliation"] = "PASS" if not self.portfolio.has_unresolved_unknown_orders() else "FAIL"

        if self.portfolio.has_unresolved_unknown_orders():
            checks["unknown_orders"] = "FAIL"
            reasons.append("Unresolved UNKNOWN_REQUIRES_RECONCILIATION orders exist")
        else:
            checks["unknown_orders"] = "PASS"

        # 4. Mandatory Telegram Delivery Readiness
        if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
            if not self.telegram.is_configured:
                checks["telegram_delivery"] = "FAIL"
                reasons.append("Telegram credentials missing or invalid")
            elif not self.telegram_startup_verified and self.telegram.delivered_count == 0:
                checks["telegram_delivery"] = "FAIL"
                reasons.append("Telegram startup delivery not verified")
            else:
                checks["telegram_delivery"] = "PASS"
        else:
            checks["telegram_delivery"] = "PASS" if self.telegram.is_configured else "LOCAL_OPTIONAL"

        # 5. Global Pause, Safe Mode & Guardian Kill-Switch
        if self.guardian.kill_switch.is_active:
            checks["guardian_kill_switch"] = "ENGAGED"
            reasons.append(f"Guardian kill-switch active: {self.guardian.kill_switch.trigger_reason}")
        else:
            checks["guardian_kill_switch"] = "PASS"

        if self.state_mgr.safe_mode:
            checks["safe_mode"] = "ACTIVE"
            reasons.append("System SAFE_MODE active")
        else:
            checks["safe_mode"] = "PASS"

        if self.state_mgr.is_paused and not ignore_pause:
            checks["system_pause"] = "ACTIVE"
            reasons.append("System is PAUSED by operator")
        else:
            checks["system_pause"] = "PAUSED_IGNORED" if self.state_mgr.is_paused else "PASS"

        # 6. Live Trading Lock
        if self.state_mgr.environment.upper() == "LIVE" and self.guardian.policy.live_risk_budget <= 0.0:
            checks["live_lock"] = "LOCKED"
            reasons.append("Live risk budget is $0.00")

        exec_allowed = len(reasons) == 0
        return ReadinessResult(
            environment=self.state_mgr.environment,
            deployment_classification=deploy_env,
            ready=exec_allowed,
            execution_allowed=exec_allowed,
            checks=checks,
            blocking_reasons=reasons,
        )


class ExecutionControl:
    """
    Single atomic execution interlock governing pause/resume and final broker submission (Section 2).
    """

    def __init__(
        self,
        state_mgr: SystemStateManager,
        portfolio: PaperPortfolio,
        guardian: SukoonGuardianEngine,
        ledger: EventLedger,
        readiness_gate: ExecutionReadinessGate,
    ) -> None:
        self.state_mgr = state_mgr
        self.portfolio = portfolio
        self.guardian = guardian
        self.ledger = ledger
        self.readiness_gate = readiness_gate
        self._lock = threading.RLock()
        self._generation: int = 0

    def is_paused(self) -> bool:
        return self.state_mgr.is_paused

    @property
    def generation(self) -> int:
        return self._generation

    def request_pause(self, actor: str, reason: str) -> int:
        """Persists pause state atomically before returning and increments generation to invalidate in-flight scans."""
        with self._lock:
            self.state_mgr.pause(reason=reason, authorized_by=actor)
            self._generation += 1
            self.ledger.append(EventEnvelope.create(
                event_type=EventType.SYSTEM_PAUSED,
                source="execution_control",
                environment=self.state_mgr.environment,
                payload={"actor": actor, "reason": reason, "generation": self._generation},
            ))
            return self._generation

    def request_resume(self, actor: str) -> Tuple[bool, str]:
        """Resumes only after fresh broker reconciliation and full readiness verification (Section 2.5)."""
        with self._lock:
            if self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
                rec = self.portfolio.reconcile_with_broker()
                if not rec.is_synchronized:
                    return False, f"Resume denied: broker reconciliation failed ({rec.position_mismatches})"

            res = self.readiness_gate.evaluate(ignore_pause=True)
            if not res.execution_allowed:
                return False, f"Resume denied: {'; '.join(res.blocking_reasons)}"

            self.state_mgr.resume()
            self._generation += 1
            self.ledger.append(EventEnvelope.create(
                event_type=EventType.SYSTEM_STARTED,
                source="execution_control",
                environment=self.state_mgr.environment,
                payload={"actor": actor, "action": "RESUMED", "generation": self._generation},
            ))
            return True, "SYSTEM_RESUMED"

    def can_submit_order(self, expected_generation: Optional[int] = None) -> Tuple[bool, str]:
        with self._lock:
            if expected_generation is not None and expected_generation != self._generation:
                return False, "Execution control state changed during scan (pause/resume race prevented)"
            if self.state_mgr.is_paused:
                return False, "System is PAUSED"
            if self.state_mgr.safe_mode:
                return False, "System is in SAFE_MODE"
            if self.guardian.kill_switch.is_active:
                return False, f"Guardian kill-switch engaged: {self.guardian.kill_switch.trigger_reason}"
            if self.portfolio.has_unresolved_unknown_orders():
                return False, "Unresolved unknown broker order requires reconciliation"
            res = self.readiness_gate.evaluate()
            if not res.execution_allowed:
                return False, "; ".join(res.blocking_reasons)
            return True, "ALLOWED"

    def assert_submission_allowed(self, expected_generation: Optional[int] = None) -> None:
        ok, reason = self.can_submit_order(expected_generation=expected_generation)
        if not ok:
            raise RuntimeError(f"Execution interlock blocked order submission: {reason}")

    def execute_atomic_submission(self, fn: Callable[[], Any], expected_generation: Optional[int] = None) -> Any:
        """Holds the execution lock across final permission check and broker dispatch."""
        with self._lock:
            self.assert_submission_allowed(expected_generation=expected_generation)
            return fn()

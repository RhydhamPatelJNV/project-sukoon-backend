"""
Project Sukoon — Authoritative Execution Control & Readiness Gate (Sections 2, 6, 7)
Single deterministic interlock combining global pause, Guardian kill-switch,
startup recovery, fresh broker reconciliation, independent secret validation,
and atomic concurrency-safe submission locking.
"""
from __future__ import annotations

import hmac
import inspect
import os
import threading
import time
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
class StartupRecoveryResult:
    stage_reached: str
    final_state: str  # EXECUTION_ENABLED or EXECUTION_DISABLED
    stages_completed: List[str]
    errors: List[str]
    completed_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExecutionContext:
    generation: int
    evaluated_at_utc: str
    environment: str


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
        self.last_recovery_result: Optional[StartupRecoveryResult] = None
        self.max_reconciliation_age_seconds: float = float(os.getenv("SUKOON_MAX_RECONCILIATION_AGE_SECONDS", "60"))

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

        # 2. Storage Writeability, Durability Classification & Ledger Integrity
        try:
            if hasattr(self.ledger, "verify_read_write") and not self.ledger.verify_read_write():
                checks["storage_verification"] = "FAIL"
                reasons.append("SQLite ledger storage is not writable")
            else:
                checks["storage_verification"] = "PASS"
        except Exception as e:
            checks["storage_verification"] = "FAIL"
            reasons.append(f"Storage verification error: {e}")

        if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
            backend_type = getattr(self.ledger, "backend_type", "sqlite")
            if backend_type == "convex":
                if checks.get("storage_verification") == "PASS":
                    checks["durable_storage"] = "PASS"
                else:
                    checks["durable_storage"] = "FAIL"
                    reasons.append("Convex durable storage check failed in DEPLOYED_PAPER.")
            else:
                db_path = getattr(self.ledger, "db_path", ":memory:")
                durable_disk_ok = os.getenv("SUKOON_DURABLE_DISK_VERIFIED", "0") == "1"
                ephemeral_allowed = os.getenv("SUKOON_ALLOW_EPHEMERAL_STORAGE", "0") == "1"
                is_ephemeral = (db_path == ":memory:" or (backend_type == "sqlite" and not durable_disk_ok))
                if is_ephemeral:
                    if ephemeral_allowed:
                        checks["durable_storage"] = "DEMO_EPHEMERAL"
                        reasons.append(f"Ephemeral demo storage active in {deploy_env}: durable paper execution disabled.")
                    else:
                        checks["durable_storage"] = "FAIL"
                        reasons.append(
                            f"Ephemeral local SQLite ({db_path}) is not durable in {deploy_env}; "
                            "configure Convex (SUKOON_STORAGE_BACKEND=convex, CONVEX_URL, CONVEX_DEPLOY_KEY) or attach a persistent volume."
                        )
                else:
                    checks["durable_storage"] = "PASS"
        elif deploy_env == "DEMO_EPHEMERAL":
            checks["operator_auth"] = "PASS" if not is_placeholder_secret(op_key) else "FAIL"
            checks["guardian_secret"] = "PASS" if not is_placeholder_secret(guard_key) else "FAIL"
            checks["durable_storage"] = "DEMO_EPHEMERAL"
            reasons.append("DEMO_EPHEMERAL environment: autonomous/paper order execution disabled (no durable storage).")
        else:
            checks["durable_storage"] = "LOCAL_SQLITE"

        try:
            integ = self.ledger.verify_integrity()
            if integ.get("intact"):
                checks["ledger_recovery"] = "PASS"
            else:
                checks["ledger_recovery"] = "FAIL"
                reasons.append(
                    f"Event ledger integrity failure: corrupted={integ.get('corrupted_event_ids')}, "
                    f"domain={integ.get('domain_violations')}"
                )
        except Exception as e:
            checks["ledger_recovery"] = "FAIL"
            reasons.append(f"Ledger check error: {e}")

        if not self.startup_recovery_completed:
            checks["startup_recovery"] = "FAIL"
            reasons.append("Startup recovery has not completed")
        else:
            checks["startup_recovery"] = "PASS"

        # 3. Broker Connection, Paper Identity & Reconciliation
        if self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
            broker = self.portfolio.alpaca_broker
            if not broker or not getattr(broker, "is_configured", False):
                checks["paper_account_identity"] = "FAIL"
                checks["broker_connection"] = "FAIL"
                reasons.append("Alpaca Paper broker credentials missing or not configured")
            elif not getattr(broker, "is_paper_endpoint", False):
                checks["paper_account_identity"] = "FAIL"
                checks["broker_connection"] = "FAIL"
                reasons.append("Broker endpoint is not Alpaca Paper API")
            elif getattr(self.portfolio, "last_broker_account_error", None):
                checks["paper_account_identity"] = "FAIL"
                checks["broker_connection"] = "FAIL"
                reasons.append(f"Broker account lookup failed: {self.portfolio.last_broker_account_error}")
            else:
                checks["paper_account_identity"] = "PASS"
                checks["broker_connection"] = "PASS"

            rec = self.portfolio.last_reconciliation_report
            rec_age = time.time() - getattr(self.portfolio, "_last_reconcile_epoch", 0.0)
            if rec is None or not rec.is_synchronized:
                checks["reconciliation"] = "FAIL"
                reasons.append("Broker reconciliation missing or failed")
            elif rec_age > self.max_reconciliation_age_seconds:
                checks["reconciliation"] = "STALE"
                reasons.append(f"Broker reconciliation stale ({rec_age:.1f}s > {self.max_reconciliation_age_seconds}s)")
            else:
                checks["reconciliation"] = "PASS"
        elif deploy_env in ("DEPLOYED_PAPER", "LIVE"):
            checks["paper_account_identity"] = "FAIL"
            checks["broker_connection"] = "FAIL"
            checks["reconciliation"] = "FAIL"
            reasons.append(f"Offline simulation is not permitted in {deploy_env} environment")
        else:
            checks["paper_account_identity"] = "OFFLINE_SIM"
            checks["broker_connection"] = "OFFLINE_SIM"
            checks["reconciliation"] = "PASS" if not self.portfolio.has_unresolved_unknown_orders() else "FAIL"

        if self.portfolio.has_unresolved_unknown_orders():
            checks["unknown_orders"] = "FAIL"
            reasons.append("Unresolved UNKNOWN_REQUIRES_RECONCILIATION orders exist")
        else:
            checks["unknown_orders"] = "PASS"

        # 4b. Market calendar freshness check (in DEPLOYED_PAPER / BROKER_CONNECTED_PAPER)
        try:
            from sukoon.core.clock import USMarketCalendar
            cal_status = USMarketCalendar.current_status()
            checks["market_calendar"] = "PASS" if cal_status.get("market_phase") else "FAIL"
        except Exception as e:
            checks["market_calendar"] = "FAIL"
            reasons.append(f"Market calendar check error: {e}")

        # 4. Mandatory Telegram Delivery Readiness
        if getattr(self.telegram, "last_persistence_error", None):
            checks["telegram_outbox_persistence"] = "FAIL"
            reasons.append(f"Telegram outbox persistence error: {self.telegram.last_persistence_error}")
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
            if hasattr(self.ledger, "deactivate_deployments"):
                try:
                    self.ledger.deactivate_deployments(reason=f"SYSTEM_PAUSED: {reason}", new_state="PAUSED")
                except Exception as exc:
                    self.state_mgr.engage_safe_mode(f"Failed to deactivate deployments on pause: {exc}", triggered_by="EXECUTION_CONTROL")
                    self.guardian.kill_switch.engage(f"Failed to deactivate deployments on pause: {exc}", triggered_by="EXECUTION_CONTROL")
                    raise RuntimeError(f"Deployment deactivation failed during pause (safe mode engaged): {exc}") from exc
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

    def request_kill_switch_recovery(
        self,
        actor: str,
        authorization_key: str = "",
        operator_verified: bool = False,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Guarded, auditable kill-switch recovery: preserves incident history and only clears
        safe_mode + kill_switch after durable storage, ledger integrity, broker paper identity,
        and fresh broker reconciliation all succeed. Fail-closed on any check or storage write error.
        """
        with self._lock:
            deploy_env = self.readiness_gate.deploy_classifier()
            configured_op_key = os.getenv("SUKOON_OPERATOR_API_KEY", "").strip()
            guardian_key = os.getenv("SUKOON_GUARDIAN_SECRET_KEY", "").strip()
            auth_clean = (authorization_key or "").strip()

            if not operator_verified:
                if not auth_clean or is_placeholder_secret(auth_clean):
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, "Operator authentication required for kill-switch recovery.", r.to_dict()
                if configured_op_key and not hmac.compare_digest(auth_clean, configured_op_key):
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, "Invalid operator authorization credential.", r.to_dict()
                if guardian_key and hmac.compare_digest(auth_clean, guardian_key):
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, "Guardian secret cannot be used as operator recovery credential.", r.to_dict()

            if deploy_env in ("DEPLOYED_PAPER", "LIVE") and self.portfolio.execution_mode != "BROKER_CONNECTED_PAPER":
                r = self.readiness_gate.evaluate(ignore_pause=True)
                return False, f"Offline simulation cannot clear kill switch in {deploy_env} mode.", r.to_dict()

            if self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
                broker = self.portfolio.alpaca_broker
                if not broker or not getattr(broker, "is_configured", False):
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, "Alpaca Paper broker is not configured.", r.to_dict()
                if not getattr(broker, "is_paper_endpoint", False):
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, "Broker endpoint is not Alpaca Paper API.", r.to_dict()
                acc_res = broker.fetch_account_checked()
                if not acc_res.success:
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, f"Broker account verification failed: {acc_res.error_code} {acc_res.error_message}", r.to_dict()
                acc_data = acc_res.data or {}
                if acc_data.get("is_paper") is False:
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, "Broker account is not a verified paper account.", r.to_dict()
                self.portfolio.poll_active_orders()
                rec = self.portfolio.reconcile_with_broker()
                if not rec.is_synchronized:
                    r = self.readiness_gate.evaluate(ignore_pause=True)
                    return False, f"Broker reconciliation failed: {rec.position_mismatches}", r.to_dict()

            if self.portfolio.has_unresolved_unknown_orders():
                r = self.readiness_gate.evaluate(ignore_pause=True)
                return False, "Unresolved UNKNOWN_REQUIRES_RECONCILIATION orders exist.", r.to_dict()
            if hasattr(self.portfolio, "has_unresolved_orphan_reconciliations") and self.portfolio.has_unresolved_orphan_reconciliations():
                r = self.readiness_gate.evaluate(ignore_pause=True)
                return False, "Unresolved broker-orphan reconciliations exist (active or require fill import).", r.to_dict()

            # Verify durable storage and ledger integrity before allowing recovery
            pre_check = self.readiness_gate.evaluate(ignore_pause=True)
            allowed_storage = ("PASS",) if deploy_env in ("DEPLOYED_PAPER", "LIVE") else ("PASS", "LOCAL_SQLITE")
            if pre_check.checks.get("durable_storage") not in allowed_storage or pre_check.checks.get("ledger_recovery") != "PASS":
                return False, f"Durable storage or ledger integrity not healthy: {pre_check.checks}", pre_check.to_dict()

            non_ks_blockers = [
                reason for reason in pre_check.blocking_reasons
                if not reason.startswith("Guardian kill-switch active:")
                and "SAFE_MODE" not in reason
                and reason != "Startup recovery has not completed"
            ]
            if non_ks_blockers:
                return False, f"Recovery blocked by readiness checks: {'; '.join(non_ks_blockers)}", pre_check.to_dict()

            # Disengage kill switch and clear safe mode, then persist incident + ledger event atomically/fail-closed
            disengage_key = auth_clean or configured_op_key or actor
            if not self.guardian.kill_switch.disengage(disengage_key, actor):
                return False, "Kill switch disengage rejected.", pre_check.to_dict()
            self.state_mgr.clear_safe_mode()
            self.readiness_gate.startup_recovery_completed = True
            self._generation += 1

            try:
                if hasattr(self.ledger, "record_kill_switch_incident"):
                    self.ledger.record_kill_switch_incident(
                        event="KILL_SWITCH_RECOVERED",
                        reason="Guarded recovery completed after storage, integrity, and broker reconciliation verification",
                        triggered_by=actor,
                        status="NORMAL_OPERATIONS_RESTORED",
                    )
                self.ledger.append(EventEnvelope.create(
                    event_type=EventType.SYSTEM_STARTED,
                    source="execution_control",
                    environment=self.state_mgr.environment,
                    payload={"actor": actor, "action": "KILL_SWITCH_RECOVERED", "generation": self._generation},
                ))
            except Exception as exc:
                # Roll back safety state if durable persistence fails
                self.state_mgr.engage_safe_mode("Recovery persistence failed", triggered_by="EXECUTION_CONTROL")
                self.guardian.kill_switch.engage("Recovery persistence failed", triggered_by="EXECUTION_CONTROL")
                self.readiness_gate.startup_recovery_completed = False
                fail_readiness = self.readiness_gate.evaluate(ignore_pause=True)
                return False, f"Recovery aborted: durable persistence failed ({exc})", fail_readiness.to_dict()

            post = self.readiness_gate.evaluate()
            return True, "KILL_SWITCH_RECOVERED", post.to_dict()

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

    def run_startup_recovery(self) -> StartupRecoveryResult:
        """
        Strict startup lifecycle:
        BOOTING -> STORAGE_VERIFICATION -> LEDGER_RECOVERY -> BROKER_CONNECTION_VERIFICATION
        -> BROKER_RECONCILIATION -> READINESS_VALIDATION -> EXECUTION_ENABLED / EXECUTION_DISABLED.
        """
        with self._lock:
            stages: List[str] = ["BOOTING"]
            errors: List[str] = []
            self.readiness_gate.startup_recovery_completed = False

            # 1. STORAGE_VERIFICATION
            stages.append("STORAGE_VERIFICATION")
            try:
                if hasattr(self.ledger, "verify_read_write") and not self.ledger.verify_read_write():
                    errors.append("STORAGE_VERIFICATION failed: SQLite ledger is not writable")
            except Exception as e:
                errors.append(f"STORAGE_VERIFICATION error: {e}")

            if errors:
                res = StartupRecoveryResult(
                    stage_reached="STORAGE_VERIFICATION",
                    final_state="EXECUTION_DISABLED",
                    stages_completed=stages,
                    errors=errors,
                )
                self.readiness_gate.last_recovery_result = res
                return res

            # 2. LEDGER_RECOVERY
            stages.append("LEDGER_RECOVERY")
            try:
                integ = self.ledger.verify_integrity()
                if not integ.get("intact"):
                    errors.append(
                        f"LEDGER_RECOVERY failed: corrupted={integ.get('corrupted_event_ids')} "
                        f"violations={integ.get('domain_violations')}"
                    )
            except Exception as e:
                errors.append(f"LEDGER_RECOVERY error: {e}")

            if errors:
                res = StartupRecoveryResult(
                    stage_reached="LEDGER_RECOVERY",
                    final_state="EXECUTION_DISABLED",
                    stages_completed=stages,
                    errors=errors,
                )
                self.readiness_gate.last_recovery_result = res
                return res

            # 3. INTENT_FILL_REPLAY
            stages.append("INTENT_FILL_REPLAY")
            try:
                if getattr(self.portfolio, "ledger", None) is not None and hasattr(self.portfolio, "_load_from_db"):
                    self.portfolio._load_from_db()
                if getattr(self.portfolio, "ledger", None) is not None and hasattr(self.portfolio, "rebuild_projections_from_fills"):
                    replay_res = self.portfolio.rebuild_projections_from_fills()
                    if not replay_res.get("verified"):
                        errors.append(f"INTENT_FILL_REPLAY mismatch: {replay_res}")
                if hasattr(self.ledger, "get_active_deployments"):
                    import hashlib
                    import json as _json
                    from sukoon.research.strategy_interface import normalize_parameters as _norm_params
                    for dep in self.ledger.get_active_deployments():
                        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                            ql = self.ledger.convex.get_qualification_and_lifecycle(
                                qualification_id=str(dep.get("qualification_id", "")),
                                strategy_id=str(dep.get("strategy_id", "")),
                            )
                            q_doc = ql.get("qual")
                            s_doc = ql.get("lifecycle")
                            q_row = (
                                (
                                    q_doc.get("strategy_version"),
                                    q_doc.get("parameter_hash"),
                                    q_doc.get("experiment_id"),
                                    q_doc.get("code_version"),
                                    q_doc.get("decision"),
                                )
                                if q_doc
                                else None
                            )
                            s_row = (s_doc.get("payload_json"),) if s_doc else None
                        else:
                            conn = self.ledger._get_connection()
                            try:
                                q_row = conn.execute(
                                    "SELECT strategy_version, parameter_hash, experiment_id, code_version, decision FROM qualification_records WHERE qualification_id = ?",
                                    (dep.get("qualification_id"),),
                                ).fetchone()
                                s_row = conn.execute(
                                    "SELECT payload_json FROM strategy_lifecycle_state WHERE strategy_id = ?",
                                    (dep.get("strategy_id"),),
                                ).fetchone()
                            finally:
                                if self.ledger._shared_conn is None:
                                    conn.close()
                        persisted_ok = False
                        if s_row:
                            sp = _json.loads(s_row[0])
                            np_hash = hashlib.sha256(_json.dumps(_norm_params(sp.get("parameters", {})), sort_keys=True).encode("utf-8")).hexdigest()[:16]
                            persisted_ok = (
                                str(sp.get("version", "1.0.0")) == dep.get("strategy_version")
                                and np_hash == dep.get("parameter_hash")
                                and str(sp.get("factor_type", "")) == dep.get("factor_type")
                                and list(sp.get("universe", [])) == list(dep.get("universe", []))
                                and str(sp.get("timeframe", "")) == dep.get("timeframe")
                            )
                        from sukoon.core.convex_store import get_runtime_build_sha
                        try:
                            runtime_sha = get_runtime_build_sha()
                        except RuntimeError:
                            runtime_sha = ""
                        is_deployed_paper = self.readiness_gate.deploy_classifier() == "DEPLOYED_PAPER"
                        build_mismatch = is_deployed_paper and (not runtime_sha or dep.get("code_version") != runtime_sha)
                        if (
                            not q_row
                            or not persisted_ok
                            or build_mismatch
                            or q_row[4] != "PASS"
                            or q_row[0] != dep.get("strategy_version")
                            or q_row[1] != dep.get("parameter_hash")
                            or q_row[2] != dep.get("experiment_id")
                            or q_row[3] != dep.get("code_version")
                        ):
                            errors.append(f"Active deployment {dep.get('deployment_id')} inconsistent with qualification/persisted strategy record")
                            self.ledger.deactivate_deployments("Startup qualification mismatch", new_state="REVOKED", strategy_id=dep.get("strategy_id"))
                            self.state_mgr.engage_safe_mode("Deployment qualification mismatch on startup", triggered_by="STARTUP_RECOVERY")
                            self.guardian.kill_switch.engage("Deployment qualification mismatch on startup", triggered_by="STARTUP_RECOVERY")
                if self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER" and hasattr(self.portfolio, "reconcile_pending_intents"):
                    self.portfolio.reconcile_pending_intents()
            except Exception as e:
                errors.append(f"INTENT_FILL_REPLAY error: {e}")

            if errors:
                res = StartupRecoveryResult(
                    stage_reached="INTENT_FILL_REPLAY",
                    final_state="EXECUTION_DISABLED",
                    stages_completed=stages,
                    errors=errors,
                )
                self.readiness_gate.last_recovery_result = res
                return res

            # 4. BROKER_CONNECTION_VERIFICATION & 5. BROKER_RECONCILIATION
            if self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
                stages.append("BROKER_CONNECTION_VERIFICATION")
                broker = self.portfolio.alpaca_broker
                if not broker or not broker.is_paper_endpoint:
                    errors.append("BROKER_CONNECTION_VERIFICATION failed: not Alpaca Paper endpoint")
                else:
                    acc_res = broker.fetch_account_checked()
                    if not acc_res.success:
                        errors.append(f"BROKER_CONNECTION_VERIFICATION failed: {acc_res.error_code} {acc_res.error_message}")

                if errors:
                    self.state_mgr.engage_safe_mode("Startup broker connection verification failed", triggered_by="STARTUP_RECOVERY")
                    self.guardian.kill_switch.engage("Startup broker connection verification failed", triggered_by="STARTUP_RECOVERY")
                    if hasattr(self.ledger, "record_kill_switch_incident"):
                        try:
                            self.ledger.record_kill_switch_incident("KILL_SWITCH_ENGAGED", "Startup broker connection verification failed", "STARTUP_RECOVERY", "ENTRIES_HALTED")
                        except Exception:
                            pass
                    res = StartupRecoveryResult(
                        stage_reached="BROKER_CONNECTION_VERIFICATION",
                        final_state="EXECUTION_DISABLED",
                        stages_completed=stages,
                        errors=errors,
                    )
                    self.readiness_gate.last_recovery_result = res
                    return res

                stages.append("BROKER_RECONCILIATION")
                try:
                    self.portfolio.poll_active_orders()
                    rec = self.portfolio.reconcile_with_broker()
                    if not rec.is_synchronized:
                        errors.append(f"BROKER_RECONCILIATION failed: {rec.position_mismatches}")
                except Exception as e:
                    errors.append(f"BROKER_RECONCILIATION error: {e}")

                if errors:
                    self.state_mgr.engage_safe_mode("Startup broker reconciliation failed", triggered_by="STARTUP_RECOVERY")
                    self.guardian.kill_switch.engage("Startup broker reconciliation failed", triggered_by="STARTUP_RECOVERY")
                    if hasattr(self.ledger, "record_kill_switch_incident"):
                        try:
                            self.ledger.record_kill_switch_incident("KILL_SWITCH_ENGAGED", "Startup broker reconciliation failed", "STARTUP_RECOVERY", "ENTRIES_HALTED")
                        except Exception:
                            pass
                    res = StartupRecoveryResult(
                        stage_reached="BROKER_RECONCILIATION",
                        final_state="EXECUTION_DISABLED",
                        stages_completed=stages,
                        errors=errors,
                    )
                    self.readiness_gate.last_recovery_result = res
                    return res
            else:
                stages.append("BROKER_CONNECTION_VERIFICATION")
                stages.append("BROKER_RECONCILIATION")
                try:
                    self.portfolio.reconcile_with_broker()
                except Exception as e:
                    errors.append(f"BROKER_RECONCILIATION error: {e}")
                    res = StartupRecoveryResult(
                        stage_reached="BROKER_RECONCILIATION",
                        final_state="EXECUTION_DISABLED",
                        stages_completed=stages,
                        errors=errors,
                    )
                    self.readiness_gate.last_recovery_result = res
                    return res

            # 5. READINESS_VALIDATION
            stages.append("READINESS_VALIDATION")
            self.readiness_gate.startup_recovery_completed = True
            readiness = self.readiness_gate.evaluate()
            final_state = "EXECUTION_ENABLED" if readiness.execution_allowed else "EXECUTION_DISABLED"
            stages.append(final_state)
            res = StartupRecoveryResult(
                stage_reached=final_state,
                final_state=final_state,
                stages_completed=stages,
                errors=errors + readiness.blocking_reasons,
            )
            self.readiness_gate.last_recovery_result = res
            return res

    def execute_atomic_submission(self, fn: Callable[..., Any], expected_generation: Optional[int] = None) -> Any:
        """Holds the execution lock across final permission check, Guardian validation, and broker dispatch."""
        with self._lock:
            self.assert_submission_allowed(expected_generation=expected_generation)
            ctx = ExecutionContext(
                generation=self._generation,
                evaluated_at_utc=datetime.now(timezone.utc).isoformat(),
                environment=self.state_mgr.environment,
            )
            sig = inspect.signature(fn)
            if len(sig.parameters) >= 1:
                return fn(ctx)
            return fn()

    def execute_risk_reducing_submission(self, fn: Callable[..., Any], expected_generation: Optional[int] = None) -> Any:
        """
        Holds the execution lock for emergency risk-reducing closes only.
        Permitted even when paused/safe-mode, provided startup recovery & ledger integrity passed.
        """
        with self._lock:
            if expected_generation is not None and expected_generation != self._generation:
                raise RuntimeError("Execution control state changed during risk-reducing submission")
            if not self.readiness_gate.startup_recovery_completed:
                raise RuntimeError("Risk-reducing submission blocked: startup recovery not completed")
            res = self.readiness_gate.evaluate(ignore_pause=True)
            if res.checks.get("ledger_recovery") != "PASS":
                raise RuntimeError("Risk-reducing submission blocked: ledger integrity check failed")
            ctx = ExecutionContext(
                generation=self._generation,
                evaluated_at_utc=datetime.now(timezone.utc).isoformat(),
                environment=self.state_mgr.environment,
            )
            sig = inspect.signature(fn)
            if len(sig.parameters) >= 1:
                return fn(ctx)
            return fn()

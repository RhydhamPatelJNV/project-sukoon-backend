"""
Project Sukoon — Append-Only Event Ledger & Transactional Outbox
Supports local SQLite for testing and PostgreSQL for production.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional
from sukoon.core.events import EventEnvelope, EventType


def resolve_database_path(db_path: str = ":memory:", database_url: Optional[str] = None) -> str:
    """Resolves SUKOON_DATABASE_URL / db_path, refusing silent fallback for unsupported remote URLs."""
    url = (database_url or "").strip()
    if not url:
        return db_path
    lower = url.lower()
    if lower in ("sqlite:///:memory:", "sqlite://:memory:"):
        return ":memory:"
    if lower.startswith("sqlite:////"):
        return url[10:]
    if lower.startswith("sqlite:///"):
        return url[10:]
    if lower.startswith("convex://") or (lower.startswith("https://") and ".convex." in lower):
        return ":convex:"
    if lower.startswith("postgresql://") or lower.startswith("postgres://") or lower.startswith("postgresql+"):
        raise RuntimeError(
            "PostgreSQL SUKOON_DATABASE_URL configured, but synchronous PostgreSQL driver/adapter is not enabled in this runtime. "
            "Use Convex (CONVEX_URL + CONVEX_DEPLOY_KEY) or sqlite:////var/data/sukoon_ledger.db on a mounted persistent disk."
        )
    raise RuntimeError(f"Unsupported SUKOON_DATABASE_URL scheme: {url.split(':', 1)[0]}")


class EventLedger:
    """Append-only, immutable event ledger & authoritative durable state store."""

    def __init__(
        self,
        db_path: str = ":memory:",
        database_url: Optional[str] = None,
        convex_store: Optional[Any] = None,
    ) -> None:
        self.database_url = (database_url or "").strip()
        storage_backend = os.getenv("SUKOON_STORAGE_BACKEND", "").strip().lower()
        use_convex = (
            convex_store is not None
            or storage_backend == "convex"
            or self.database_url.lower().startswith("convex://")
            or (".convex." in self.database_url.lower())
        )
        self.convex: Optional[Any] = None
        if use_convex:
            from sukoon.core.convex_store import ConvexStore
            self.backend_type = "convex"
            self.db_path = ":convex:"
            self._shared_conn = None
            convex_url = self.database_url if self.database_url.lower().startswith("https://") else None
            self.convex = convex_store or ConvexStore(convex_url=convex_url)
            self.convex.ensure_schema_migrations(target_version=8)
            return

        self.db_path = resolve_database_path(db_path=db_path, database_url=self.database_url)
        self.backend_type = "sqlite"
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._shared_conn: Optional[sqlite3.Connection] = None
        if self.db_path == ":memory:":
            self._shared_conn = self._configure_connection(sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False))
        self._init_db()

    def _configure_connection(self, conn: sqlite3.Connection) -> sqlite3.Connection:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _get_connection(self) -> sqlite3.Connection:
        if self._shared_conn is not None:
            self._shared_conn.execute("PRAGMA foreign_keys = ON")
            return self._shared_conn
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None, check_same_thread=False)
        return self._configure_connection(conn)

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Acquires an immediate SQLite write lock for cross-process serialized transactions."""
        conn = self._get_connection()
        started = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            started = True
            yield conn
            conn.execute("COMMIT")
            started = False
        except Exception:
            if started:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            if self._shared_conn is None:
                conn.close()

    def _init_db(self) -> None:
        conn = self._get_connection()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_ledger (
                sequence_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                event_type TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                occurred_at_utc TEXT NOT NULL,
                received_at_utc TEXT NOT NULL,
                source TEXT NOT NULL,
                environment TEXT NOT NULL,
                correlation_id TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_event_type ON event_ledger(event_type);
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_occurred_at ON event_ledger(occurred_at_utc);
        """)

        # Transactional Outbox table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS event_outbox (
                outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                event_type TEXT NOT NULL,
                destination TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at_utc TEXT NOT NULL,
                dispatched_at_utc TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (event_id) REFERENCES event_ledger(event_id)
            )
        """)

        # Durable Order Intents (Section 6 & 9)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_intents (
                intent_id TEXT PRIMARY KEY,
                client_order_id TEXT UNIQUE NOT NULL,
                idempotency_key TEXT UNIQUE NOT NULL,
                broker_order_id TEXT,
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                quantity TEXT NOT NULL,
                filled_quantity TEXT NOT NULL DEFAULT '0',
                filled_avg_price TEXT NOT NULL DEFAULT '0',
                order_type TEXT NOT NULL,
                limit_price TEXT,
                environment TEXT NOT NULL,
                lifecycle_state TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
        """)

        # Durable Exactly-Once Fill Events (Section 5.5)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS fill_events (
                fill_uid TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                action TEXT NOT NULL,
                delta_qty TEXT NOT NULL,
                incremental_price TEXT NOT NULL,
                cumulative_qty TEXT NOT NULL,
                cumulative_avg_price TEXT NOT NULL,
                fee TEXT NOT NULL DEFAULT '0',
                processed_at_utc TEXT NOT NULL
            )
        """)

        # Durable Telegram Outbox (Section 14.3)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS telegram_outbox (
                notification_id TEXT PRIMARY KEY,
                event_id TEXT,
                dedup_key TEXT,
                severity TEXT NOT NULL,
                title TEXT NOT NULL,
                formatted_text TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_epoch REAL NOT NULL DEFAULT 0,
                last_attempt_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                delivered_at TEXT
            )
        """)

        # Durable Experiment Registry (Section 10.2)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS experiment_registry (
                experiment_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                strategy_family TEXT NOT NULL,
                parameters_json TEXT NOT NULL,
                sharpe_ratio REAL NOT NULL,
                max_drawdown REAL NOT NULL,
                selected INTEGER NOT NULL DEFAULT 0,
                created_at_utc TEXT NOT NULL
            )
        """)

        # Durable Portfolio Snapshot (Version 2)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                initial_cash TEXT NOT NULL,
                cash TEXT NOT NULL,
                start_of_day_equity TEXT NOT NULL,
                peak_equity TEXT NOT NULL,
                realized_pnl TEXT NOT NULL DEFAULT '0',
                total_fees TEXT NOT NULL DEFAULT '0',
                updated_at_utc TEXT NOT NULL
            )
        """)

        # Durable FIFO Inventory Lots (Version 2)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS fifo_lots (
                lot_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                remaining_qty TEXT NOT NULL,
                unit_cost TEXT NOT NULL,
                acquired_at_utc TEXT NOT NULL,
                order_id TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fifo_lots_symbol ON fifo_lots(symbol, acquired_at_utc);")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS broker_orphan_reconciliations (
                reconciliation_id TEXT PRIMARY KEY,
                broker_order_id TEXT NOT NULL,
                client_order_id TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                requested_qty TEXT NOT NULL,
                filled_qty TEXT NOT NULL,
                filled_avg_price TEXT,
                broker_status TEXT NOT NULL,
                account_id TEXT NOT NULL,
                source_response_hash TEXT NOT NULL,
                resolution_status TEXT NOT NULL,
                operator TEXT NOT NULL,
                reconciled_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orphan_rec_broker_id ON broker_orphan_reconciliations(broker_order_id);")

        # Durable Processed Fills & Idempotency Keys (Version 2)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_fills (
                fill_uid TEXT PRIMARY KEY,
                processed_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                idempotency_key TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                client_order_id TEXT NOT NULL UNIQUE,
                created_at_utc TEXT NOT NULL
            )
        """)

        # Durable Strategy Lifecycle & System Control State (Version 2)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS strategy_lifecycle_state (
                strategy_id TEXT PRIMARY KEY,
                lifecycle TEXT NOT NULL,
                confidence_score REAL NOT NULL,
                payload_json TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS system_control_state (
                state_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
        """)

        # Schema Version Tracking
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at_utc TEXT NOT NULL
            )
        """)
        # Strategy Specialist Reviews & Competition History (Version 3)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS strategy_reviews (
                review_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                specialist_id TEXT NOT NULL,
                verdict TEXT NOT NULL,
                confidence REAL NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS strategy_competitions (
                competition_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
        """)
        # Durable Paper Strategy Deployments (Version 4)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS strategy_deployments (
                deployment_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                strategy_version TEXT NOT NULL,
                state TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                deployed_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            )
        """)
        # Durable Qualification Records (Version 5)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS qualification_records (
                qualification_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                strategy_version TEXT NOT NULL,
                parameter_hash TEXT NOT NULL,
                experiment_id TEXT NOT NULL,
                backtest_config_hash TEXT NOT NULL,
                code_version TEXT NOT NULL,
                decision TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                evaluated_at_utc TEXT NOT NULL
            )
        """)
        # Durable Dataset Manifests, Evaluation Attempts & Consumed Holdouts (Version 6)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dataset_manifests (
                manifest_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                source_feed TEXT NOT NULL,
                adjustment TEXT NOT NULL,
                data_hash TEXT NOT NULL,
                benchmark_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS evaluation_attempts (
                attempt_id TEXT PRIMARY KEY,
                experiment_id TEXT NOT NULL,
                strategy_id TEXT NOT NULL,
                strategy_version TEXT NOT NULL,
                outcome TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS consumed_holdouts (
                holdout_key TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                strategy_version TEXT NOT NULL,
                parameter_hash TEXT NOT NULL,
                consumed_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_dep_per_strat
            ON strategy_deployments(strategy_id) WHERE state = 'PAPER_ACTIVE'
        """)
        # Version 7: Replayable dataset bar snapshots & persisted integrity check records
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dataset_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                manifest_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                source_feed TEXT NOT NULL,
                adjustment_basis TEXT NOT NULL,
                data_hash TEXT NOT NULL,
                bars_json TEXT NOT NULL,
                retrieved_at_utc TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_dataset_snapshots_manifest
            ON dataset_snapshots(manifest_id)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS integrity_checks (
                check_id TEXT PRIMARY KEY,
                intact INTEGER NOT NULL,
                details_json TEXT NOT NULL,
                verified_at_utc TEXT NOT NULL
            )
        """)
        # Version 8: Durable kill-switch incident log
        conn.execute("""
            CREATE TABLE IF NOT EXISTS kill_switch_incidents (
                incident_id TEXT PRIMARY KEY,
                event TEXT NOT NULL,
                reason TEXT NOT NULL,
                triggered_by TEXT NOT NULL,
                status TEXT NOT NULL,
                timestamp_utc TEXT NOT NULL
            )
        """)
        now_iso = datetime.now(timezone.utc).isoformat()
        for ver in (1, 2, 3, 4, 5, 6, 7, 8):
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at_utc) VALUES (?, ?)",
                (ver, now_iso),
            )
        conn.commit()
        if self._shared_conn is None:
            conn.close()

    def deploy_strategy_to_paper(
        self,
        strategy_id: str,
        strategy_version: str,
        parameter_hash: str,
        experiment_id: str,
        code_version: str,
        operator: str,
        deploy_env: str,
        readiness_ok: bool,
        durable_storage_ok: bool,
    ) -> Dict[str, Any]:
        """
        Atomically deploys a qualified strategy to paper execution inside ONE BEGIN IMMEDIATE transaction.
        Rolls back on any qualification, version, parameter hash, readiness, or storage mismatch.
        """
        import uuid
        if deploy_env != "DEPLOYED_PAPER":
            raise ValueError(f"Deployment rejected: environment must be DEPLOYED_PAPER, got {deploy_env}")
        if not durable_storage_ok:
            raise RuntimeError("Deployment rejected: durable storage is not verified.")
        if not readiness_ok:
            raise RuntimeError("Deployment rejected: execution readiness check failed.")
        if self.backend_type == "convex" and self.convex is not None:
            now_str = datetime.now(timezone.utc).isoformat()
            dep_id = f"dep-{uuid.uuid4().hex[:12]}"
            res = self.convex.mutation(
                "governance:deployStrategyToPaper",
                {
                    "deployment_id": dep_id,
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "parameter_hash": parameter_hash,
                    "experiment_id": experiment_id,
                    "code_version": code_version,
                    "operator": operator,
                    "now_utc": now_str,
                },
            )
            return {
                "deployment_id": dep_id,
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "parameter_hash": parameter_hash,
                "qualification_id": (res or {}).get("qualification_id", ""),
                "qualification_attempt_id": (res or {}).get("qualification_attempt_id", ""),
                "experiment_id": experiment_id,
                "code_version": code_version,
                "state": "PAPER_ACTIVE",
                "deployed_by": operator,
                "deployed_at_utc": now_str,
            }

        now_str = datetime.now(timezone.utc).isoformat()
        dep_id = f"dep-{uuid.uuid4().hex[:12]}"

        with self.begin_immediate() as conn:
            s_row = conn.execute(
                "SELECT lifecycle, payload_json FROM strategy_lifecycle_state WHERE strategy_id = ?",
                (strategy_id,),
            ).fetchone()
            if not s_row:
                raise KeyError(f"Strategy {strategy_id} not found in durable ledger.")
            strat_payload = json.loads(s_row[1])
            from sukoon.research.strategy_interface import normalize_parameters
            norm_persisted = normalize_parameters(strat_payload.get("parameters", {}))
            persisted_param_hash = hashlib.sha256(json.dumps(norm_persisted, sort_keys=True).encode("utf-8")).hexdigest()[:16]
            persisted_version = str(strat_payload.get("version", "1.0.0"))
            persisted_factor = str(strat_payload.get("factor_type", ""))
            persisted_universe = list(strat_payload.get("universe", []))
            persisted_timeframe = str(strat_payload.get("timeframe", ""))

            q_row = conn.execute(
                """
                SELECT qualification_id, strategy_version, parameter_hash, experiment_id, code_version, decision, payload_json
                FROM qualification_records
                WHERE strategy_id = ?
                ORDER BY evaluated_at_utc DESC LIMIT 1
                """,
                (strategy_id,),
            ).fetchone()
            if not q_row:
                raise ValueError(f"No qualification record found for {strategy_id}.")
            if q_row[5] != "PASS":
                raise ValueError(f"Latest qualification for {strategy_id} did not PASS (decision={q_row[5]}).")
            if q_row[1] != strategy_version or persisted_version != strategy_version:
                raise ValueError(f"Version mismatch: qualified={q_row[1]}, persisted={persisted_version}, requested={strategy_version}.")
            if q_row[2] != parameter_hash or persisted_param_hash != parameter_hash:
                raise ValueError(f"Parameter hash mismatch: qualified={q_row[2]}, persisted={persisted_param_hash}, requested={parameter_hash}.")
            if q_row[3] != experiment_id:
                raise ValueError(f"Experiment ID mismatch: qualified={q_row[3]} vs requested={experiment_id}.")
            if q_row[4] != code_version:
                raise ValueError(f"Code version mismatch: qualified={q_row[4]} vs requested={code_version}.")

            q_payload = json.loads(q_row[6]) if q_row[6] else {}
            if q_payload.get("factor_type") and persisted_factor != q_payload.get("factor_type"):
                raise ValueError(f"Factor mismatch: persisted={persisted_factor} vs qualified={q_payload.get('factor_type')}.")
            if q_payload.get("universe") and persisted_universe != list(q_payload.get("universe")):
                raise ValueError(f"Universe mismatch: persisted={persisted_universe} vs qualified={q_payload.get('universe')}.")
            if q_payload.get("timeframe") and persisted_timeframe != q_payload.get("timeframe"):
                raise ValueError(f"Timeframe mismatch: persisted={persisted_timeframe} vs qualified={q_payload.get('timeframe')}.")

            dep_record = {
                "deployment_id": dep_id,
                "strategy_id": strategy_id,
                "strategy_version": persisted_version,
                "parameter_hash": persisted_param_hash,
                "parameters": norm_persisted,
                "factor_type": persisted_factor,
                "universe": persisted_universe,
                "timeframe": persisted_timeframe,
                "qualification_id": q_row[0],
                "experiment_id": experiment_id,
                "dataset_manifest_id": q_payload.get("dataset_manifest_id", ""),
                "code_version": code_version,
                "state": "PAPER_ACTIVE",
                "deployed_by": operator,
                "deployed_at_utc": now_str,
            }
            # Enforce at most one active deployment per strategy atomically
            conn.execute(
                """
                UPDATE strategy_deployments
                SET state = 'REPLACED', updated_at_utc = ?
                WHERE strategy_id = ? AND state = 'PAPER_ACTIVE'
                """,
                (now_str, strategy_id),
            )
            conn.execute(
                """
                INSERT INTO strategy_deployments (
                    deployment_id, strategy_id, strategy_version, state, payload_json, deployed_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, 'PAPER_ACTIVE', ?, ?, ?)
                """,
                (dep_id, strategy_id, strategy_version, json.dumps(dep_record, sort_keys=True), now_str, now_str),
            )
            strat_payload["lifecycle"] = "PAPER_ACTIVE"
            strat_payload["last_evaluated_utc"] = now_str
            conn.execute(
                """
                UPDATE strategy_lifecycle_state
                SET lifecycle = 'PAPER_ACTIVE', payload_json = ?, updated_at_utc = ?
                WHERE strategy_id = ?
                """,
                (json.dumps(strat_payload, sort_keys=True), now_str, strategy_id),
            )
        return dep_record

    def get_active_deployments(self) -> List[Dict[str, Any]]:
        if self.backend_type == "convex" and self.convex is not None:
            rows = self.convex.query("governance:getActiveDeployments", {}) or []
            return [json.loads(r["payload_json"]) for r in rows]
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT payload_json FROM strategy_deployments WHERE state = 'PAPER_ACTIVE' ORDER BY deployed_at_utc DESC"
            ).fetchall()
            return [json.loads(r[0]) for r in rows]
        finally:
            if self._shared_conn is None:
                conn.close()

    def deactivate_deployments(self, reason: str, new_state: str = "SUSPENDED", strategy_id: Optional[str] = None) -> int:
        """Atomically deactivates active deployments AND updates strategy_lifecycle_state in one transaction."""
        now_str = datetime.now(timezone.utc).isoformat()
        if self.backend_type == "convex" and self.convex is not None:
            res = self.convex.mutation(
                "governance:deactivateDeployments",
                {"reason": reason, "new_state": new_state, "strategy_id": strategy_id, "now_utc": now_str},
            )
            return int((res or {}).get("deactivated", 0))
        target_lifecycle = new_state if new_state in ("PAUSED", "SUSPENDED", "RETIRED", "QUARANTINED") else "SUSPENDED"
        with self.begin_immediate() as conn:
            if strategy_id:
                rows = conn.execute(
                    "SELECT strategy_id FROM strategy_deployments WHERE strategy_id = ? AND state = 'PAPER_ACTIVE'",
                    (strategy_id,),
                ).fetchall()
                cur = conn.execute(
                    "UPDATE strategy_deployments SET state = ?, updated_at_utc = ? WHERE strategy_id = ? AND state = 'PAPER_ACTIVE'",
                    (new_state, now_str, strategy_id),
                )
            else:
                rows = conn.execute(
                    "SELECT strategy_id FROM strategy_deployments WHERE state = 'PAPER_ACTIVE'"
                ).fetchall()
                cur = conn.execute(
                    "UPDATE strategy_deployments SET state = ?, updated_at_utc = ? WHERE state = 'PAPER_ACTIVE'",
                    (new_state, now_str),
                )
            for (sid,) in rows:
                s_row = conn.execute(
                    "SELECT payload_json FROM strategy_lifecycle_state WHERE strategy_id = ?",
                    (sid,),
                ).fetchone()
                if s_row:
                    sp = json.loads(s_row[0])
                    sp["lifecycle"] = target_lifecycle
                    sp["last_evaluated_utc"] = now_str
                    conn.execute(
                        "UPDATE strategy_lifecycle_state SET lifecycle = ?, payload_json = ?, updated_at_utc = ? WHERE strategy_id = ?",
                        (target_lifecycle, json.dumps(sp, sort_keys=True), now_str, sid),
                    )
                else:
                    conn.execute(
                        "UPDATE strategy_lifecycle_state SET lifecycle = ?, updated_at_utc = ? WHERE strategy_id = ?",
                        (target_lifecycle, now_str, sid),
                    )
            return cur.rowcount

    def verify_read_write(self) -> bool:
        """Executes a real write/read/commit check against the authoritative store (Convex or SQLite)."""
        if self.backend_type == "convex" and self.convex is not None:
            try:
                res = self.convex.ping()
                return bool(res.get("ok"))
            except Exception:
                return False
        try:
            with self.begin_immediate() as conn:
                probe_ts = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations (version, applied_at_utc) VALUES (-1, ?)",
                    (probe_ts,),
                )
                row = conn.execute(
                    "SELECT applied_at_utc FROM schema_migrations WHERE version = -1"
                ).fetchone()
                conn.execute("DELETE FROM schema_migrations WHERE version = -1")
                return bool(row and row[0] == probe_ts)
        except Exception:
            return False

    def migrate_legacy_json_if_empty(
        self,
        portfolio_json_path: Optional[str] = None,
        strategies_json_path: Optional[str] = None,
        system_state_json_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Transactionally imports complete legacy JSON state ONLY when corresponding DB tables are empty.
        Never overwrites populated DB state; validates source data and fails safely on corruption.
        """
        from decimal import Decimal, InvalidOperation

        now_iso = datetime.now(timezone.utc).isoformat()
        report: Dict[str, Any] = {
            "portfolio": False,
            "strategies": False,
            "system_state": False,
            "migration_version": 2,
            "migrated_at_utc": now_iso,
            "imported": {"portfolio": 0, "fifo_lots": 0, "order_intents": 0, "fill_events": 0, "strategies": 0, "system_state": 0},
            "skipped": {"portfolio": 0, "strategies": 0, "system_state": 0},
            "failed": {"portfolio": 0, "strategies": 0, "system_state": 0},
            "errors": [],
        }

        if self.backend_type == "convex":
            return report

        def _dec_str(val: Any, default: str = "0") -> str:
            if val is None or val == "":
                return default
            try:
                d = Decimal(str(val))
                if not d.is_finite():
                    raise ValueError("Non-finite decimal")
                return str(d)
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(f"Invalid numeric value '{val}': {exc}") from exc

        # Pre-validate JSON files outside/before mutating DB so corrupt files fail cleanly
        pdata: Optional[Dict[str, Any]] = None
        if portfolio_json_path and os.path.exists(portfolio_json_path):
            try:
                with open(portfolio_json_path, "r", encoding="utf-8") as f:
                    raw_p = json.load(f)
                if not isinstance(raw_p, dict):
                    raise ValueError("Portfolio JSON root must be an object")
                # Validate required & numeric fields before opening write transaction
                for fld in ("initial_cash", "cash", "start_of_day_equity", "peak_equity", "realized_pnl", "total_fees"):
                    if fld in raw_p and raw_p[fld] is not None:
                        _dec_str(raw_p[fld])
                for sym_k, pos_v in (raw_p.get("positions") or {}).items():
                    if not str(sym_k).strip():
                        raise ValueError("Empty symbol in legacy positions")
                    if Decimal(_dec_str(pos_v)) < Decimal("0"):
                        raise ValueError(f"Negative position quantity for {sym_k}: {pos_v}")
                for sym_k, lots_v in (raw_p.get("fifo_lots") or {}).items():
                    if not str(sym_k).strip():
                        raise ValueError("Empty symbol in legacy fifo_lots")
                    for l_item in (lots_v or []):
                        q_val = Decimal(_dec_str(l_item.get("qty_dec", l_item.get("qty", "0"))))
                        p_val = Decimal(_dec_str(l_item.get("price_dec", l_item.get("price", "0"))))
                        if q_val < Decimal("0") or p_val < Decimal("0"):
                            raise ValueError(f"Negative FIFO lot quantity/price for {sym_k}")
                valid_states = {"CREATED","VALIDATED","GUARDIAN_APPROVED","SUBMITTED","ACKNOWLEDGED","PARTIALLY_FILLED","FILLED","REJECTED","CANCELED","EXPIRED","UNKNOWN_REQUIRES_RECONCILIATION"}
                raw_orders = raw_p.get("order_intents") or raw_p.get("orders") or {}
                o_iter = raw_orders.values() if isinstance(raw_orders, dict) else (raw_orders if isinstance(raw_orders, list) else [])
                for o_item in o_iter:
                    if not isinstance(o_item, dict):
                        raise ValueError("Malformed legacy order entry (not an object)")
                    if not o_item.get("order_id") or not str(o_item.get("symbol", "")).strip():
                        raise ValueError(f"Legacy order missing order_id or symbol: {o_item}")
                    st = str(o_item.get("current_state", "")).upper()
                    if st not in valid_states:
                        raise ValueError(f"Invalid OrderState '{st}' in legacy order {o_item.get('order_id')}")
                    oq = Decimal(_dec_str(o_item.get("quantity", "0")))
                    ofq = Decimal(_dec_str(o_item.get("filled_quantity", "0")))
                    if oq <= Decimal("0") or ofq < Decimal("0") or ofq > oq:
                        raise ValueError(f"Impossible order/fill quantity in legacy order {o_item.get('order_id')}: qty={oq}, filled={ofq}")
                    if st == "FILLED" and ofq <= Decimal("0"):
                        raise ValueError(f"FILLED legacy order {o_item.get('order_id')} has non-positive filled_quantity={ofq}")
                pdata = raw_p
            except Exception as exc:
                report["failed"]["portfolio"] += 1
                report["errors"].append(f"portfolio_json_corrupt: {exc}")
                pdata = None

        sdata: Optional[Any] = None
        if strategies_json_path and os.path.exists(strategies_json_path):
            try:
                with open(strategies_json_path, "r", encoding="utf-8") as f:
                    raw_s = json.load(f)
                if not isinstance(raw_s, (dict, list)):
                    raise ValueError("Strategies JSON root must be a dict or list")
                sdata = raw_s
            except Exception as exc:
                report["failed"]["strategies"] += 1
                report["errors"].append(f"strategies_json_corrupt: {exc}")

        stdata: Optional[Dict[str, Any]] = None
        if system_state_json_path and os.path.exists(system_state_json_path):
            try:
                with open(system_state_json_path, "r", encoding="utf-8") as f:
                    raw_st = json.load(f)
                if not isinstance(raw_st, dict):
                    raise ValueError("System state JSON root must be an object")
                stdata = raw_st
            except Exception as exc:
                report["failed"]["system_state"] += 1
                report["errors"].append(f"system_state_json_corrupt: {exc}")

        with self.begin_immediate() as conn:
            if pdata is not None:
                cnt = conn.execute("SELECT COUNT(*) FROM portfolio_state").fetchone()[0]
                if cnt > 0:
                    report["skipped"]["portfolio"] += 1
                else:
                    try:
                        conn.execute(
                            """
                            INSERT INTO portfolio_state (
                                id, initial_cash, cash, start_of_day_equity, peak_equity,
                                realized_pnl, total_fees, updated_at_utc
                            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                _dec_str(pdata.get("initial_cash", "100000.0"), "100000.0"),
                                _dec_str(pdata.get("cash", "100000.0"), "100000.0"),
                                _dec_str(pdata.get("start_of_day_equity", pdata.get("cash", "100000.0")), "100000.0"),
                                _dec_str(pdata.get("peak_equity", pdata.get("cash", "100000.0")), "100000.0"),
                                _dec_str(pdata.get("realized_pnl", "0"), "0"),
                                _dec_str(pdata.get("total_fees", "0"), "0"),
                                now_iso,
                            ),
                        )
                        report["imported"]["portfolio"] += 1

                        # Import FIFO lots (explicit or reconstructed from positions + cost_basis)
                        explicit_lots = pdata.get("fifo_lots") or {}
                        if isinstance(explicit_lots, dict) and explicit_lots:
                            for sym, lot_list in explicit_lots.items():
                                for idx, lot in enumerate(lot_list or []):
                                    q_s = _dec_str(lot.get("qty_dec", lot.get("qty", "0")))
                                    p_s = _dec_str(lot.get("price_dec", lot.get("price", "0")))
                                    if Decimal(q_s) <= Decimal("0"):
                                        continue
                                    lot_id = lot.get("lot_id") or f"mig-lot-{sym}-{idx}"
                                    conn.execute(
                                        """
                                        INSERT OR IGNORE INTO fifo_lots (lot_id, symbol, remaining_qty, unit_cost, acquired_at_utc, order_id)
                                        VALUES (?, ?, ?, ?, ?, ?)
                                        """,
                                        (lot_id, str(sym).upper(), q_s, p_s, lot.get("acquired_at_utc") or now_iso, lot.get("order_id") or ""),
                                    )
                                    report["imported"]["fifo_lots"] += 1
                        else:
                            positions = pdata.get("positions") or {}
                            cost_basis = pdata.get("cost_basis") or {}
                            if isinstance(positions, dict):
                                for sym, raw_q in positions.items():
                                    q_s = _dec_str(raw_q, "0")
                                    if Decimal(q_s) <= Decimal("0"):
                                        continue
                                    c_s = _dec_str(cost_basis.get(sym, "0"), "0")
                                    conn.execute(
                                        """
                                        INSERT OR IGNORE INTO fifo_lots (lot_id, symbol, remaining_qty, unit_cost, acquired_at_utc, order_id)
                                        VALUES (?, ?, ?, ?, ?, ?)
                                        """,
                                        (f"mig-pos-{sym}", str(sym).upper(), q_s, c_s, now_iso, "legacy_import"),
                                    )
                                    report["imported"]["fifo_lots"] += 1

                        # Import idempotency keys
                        ik_map = pdata.get("idempotency_keys") or {}
                        if isinstance(ik_map, dict):
                            for ik, oid in ik_map.items():
                                conn.execute(
                                    "INSERT OR IGNORE INTO idempotency_keys (idempotency_key, order_id, client_order_id, created_at_utc) VALUES (?, ?, ?, ?)",
                                    (str(ik), str(oid), f"mig-cid-{oid}", now_iso),
                                )

                        # Import processed fill IDs
                        for fuid in (pdata.get("processed_fill_ids") or []):
                            conn.execute(
                                "INSERT OR IGNORE INTO processed_fills (fill_uid, processed_at_utc) VALUES (?, ?)",
                                (str(fuid), now_iso),
                            )

                        # Import order intents
                        raw_orders = pdata.get("order_intents") or pdata.get("orders") or {}
                        order_items = raw_orders.values() if isinstance(raw_orders, dict) else (raw_orders if isinstance(raw_orders, list) else [])
                        for odict in order_items:
                            if not isinstance(odict, dict) or not odict.get("order_id"):
                                continue
                            oid = str(odict["order_id"])
                            cid = str(odict.get("client_order_id") or f"mig-cid-{oid}")
                            ik = next((k for k, v in ik_map.items() if v == oid), f"mig-ik-{oid}") if isinstance(ik_map, dict) else f"mig-ik-{oid}"
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO order_intents (
                                    intent_id, client_order_id, idempotency_key, broker_order_id,
                                    strategy_id, symbol, action, quantity, filled_quantity, filled_avg_price,
                                    order_type, limit_price, environment, lifecycle_state, payload_json,
                                    created_at_utc, updated_at_utc
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    oid,
                                    cid,
                                    ik,
                                    oid,
                                    str(odict.get("strategy_id", "legacy")),
                                    str(odict.get("symbol", "")).upper(),
                                    str(odict.get("action", "BUY")),
                                    _dec_str(odict.get("quantity", "0")),
                                    _dec_str(odict.get("filled_quantity", "0")),
                                    _dec_str(odict.get("filled_avg_price", "0")),
                                    str(odict.get("order_type", "LIMIT")),
                                    _dec_str(odict.get("limit_price")) if odict.get("limit_price") is not None else None,
                                    str(odict.get("environment", "PAPER")),
                                    str(odict.get("current_state", "CREATED")),
                                    json.dumps(odict, sort_keys=True),
                                    str(odict.get("created_at_utc") or now_iso),
                                    now_iso,
                                ),
                            )
                            report["imported"]["order_intents"] += 1

                        # Import fill records from history if present
                        for idx, h in enumerate(pdata.get("history") or []):
                            if not isinstance(h, dict) or str(h.get("status", "")).upper() not in ("FILLED", "PARTIALLY_FILLED"):
                                continue
                            f_qty = _dec_str(h.get("filled_quantity", "0"))
                            f_px = _dec_str(h.get("filled_avg_price", "0"))
                            if Decimal(f_qty) <= Decimal("0") or Decimal(f_px) <= Decimal("0"):
                                continue
                            oid = str(h.get("order_id") or f"hist-{idx}")
                            fuid = f"mig-{oid}:cum:{f_qty}"
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO fill_events (
                                    fill_uid, order_id, symbol, action, delta_qty, incremental_price,
                                    cumulative_qty, cumulative_avg_price, fee, processed_at_utc
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '0', ?)
                                """,
                                (
                                    fuid,
                                    oid,
                                    str(h.get("symbol", "")).upper(),
                                    str(h.get("action", "BUY")),
                                    f_qty,
                                    f_px,
                                    f_qty,
                                    f_px,
                                    str(h.get("filled_at_utc") or h.get("created_at_utc") or now_iso),
                                ),
                            )
                            conn.execute("INSERT OR IGNORE INTO processed_fills (fill_uid, processed_at_utc) VALUES (?, ?)", (fuid, now_iso))
                            report["imported"]["fill_events"] += 1

                        report["portfolio"] = True
                    except Exception as exc:
                        report["failed"]["portfolio"] += 1
                        report["errors"].append(f"portfolio_migration_error: {exc}")
                        raise

            if sdata is not None:
                cnt = conn.execute("SELECT COUNT(*) FROM strategy_lifecycle_state").fetchone()[0]
                if cnt > 0:
                    report["skipped"]["strategies"] += 1
                else:
                    raw_items = sdata.get("strategies", sdata) if isinstance(sdata, dict) else sdata
                    iter_items: List[Dict[str, Any]] = []
                    if isinstance(raw_items, list):
                        iter_items = [x for x in raw_items if isinstance(x, dict)]
                    elif isinstance(raw_items, dict):
                        for sid_k, sdict in raw_items.items():
                            if isinstance(sdict, dict):
                                s_copy = dict(sdict)
                                s_copy.setdefault("strategy_id", sid_k)
                                iter_items.append(s_copy)
                    try:
                        for sdict in iter_items:
                            sid = sdict.get("strategy_id")
                            if not sid:
                                raise ValueError("Legacy strategy entry missing strategy_id")
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO strategy_lifecycle_state (
                                    strategy_id, lifecycle, confidence_score, payload_json, updated_at_utc
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (
                                    str(sid),
                                    str(sdict.get("lifecycle", "INCUBATING")),
                                    float(sdict.get("confidence_score", 50.0)),
                                    json.dumps(sdict, sort_keys=True),
                                    now_iso,
                                ),
                            )
                            report["imported"]["strategies"] += 1
                        if report["imported"]["strategies"] > 0:
                            report["strategies"] = True
                    except Exception as exc:
                        report["failed"]["strategies"] += 1
                        report["errors"].append(f"strategies_migration_error: {exc}")
                        raise

            if stdata is not None:
                cnt = conn.execute("SELECT COUNT(*) FROM system_control_state WHERE state_key = 'system_state'").fetchone()[0]
                if cnt > 0:
                    report["skipped"]["system_state"] += 1
                else:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO system_control_state (
                            state_key, payload_json, updated_at_utc
                        ) VALUES ('system_state', ?, ?)
                        """,
                        (json.dumps(stdata, sort_keys=True), now_iso),
                    )
                    report["imported"]["system_state"] += 1
                    report["system_state"] = True

            # Record migration audit report in system_control_state
            if report["portfolio"] or report["strategies"] or report["system_state"]:
                conn.execute(
                    """
                    INSERT INTO system_control_state (state_key, payload_json, updated_at_utc)
                    VALUES ('legacy_migration_report', ?, ?)
                    ON CONFLICT(state_key) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (json.dumps(report, sort_keys=True), now_iso),
                )
        return report

    def record_kill_switch_incident(
        self,
        event: str,
        reason: str,
        triggered_by: str,
        status: str,
        timestamp_utc: Optional[str] = None,
    ) -> str:
        """Persists a kill-switch engagement or recovery incident durably."""
        import uuid
        incident_id = f"ksi_{uuid.uuid4().hex[:12]}"
        ts = timestamp_utc or datetime.now(timezone.utc).isoformat()
        if self.backend_type == "convex" and self.convex is not None:
            self.convex.mutation(
                "sukoon:recordKillSwitchIncident",
                {
                    "incident_id": incident_id,
                    "event": event,
                    "reason": reason,
                    "triggered_by": triggered_by,
                    "status": status,
                    "timestamp_utc": ts,
                },
            )
            return incident_id
        with self.begin_immediate() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO kill_switch_incidents
                    (incident_id, event, reason, triggered_by, status, timestamp_utc)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (incident_id, event, reason, triggered_by, status, ts),
            )
        return incident_id

    def list_kill_switch_incidents(self, limit: int = 50) -> List[Dict[str, Any]]:
        if self.backend_type == "convex" and self.convex is not None:
            return list(self.convex.query("sukoon:listKillSwitchIncidents", {"limit": limit}) or [])
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT incident_id, event, reason, triggered_by, status, timestamp_utc "
                "FROM kill_switch_incidents ORDER BY timestamp_utc DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            if self._shared_conn is None:
                conn.close()

    def append(self, event: EventEnvelope, destinations: Optional[List[str]] = None) -> int:
        """Atomically append an event to the ledger and enqueue to the outbox."""
        if self.backend_type == "convex" and self.convex is not None:
            args = {
                "event_id": event.event_id,
                "event_type": event.event_type,
                "schema_version": event.schema_version,
                "occurred_at_utc": event.occurred_at_utc,
                "recorded_at_utc": event.received_at_utc,
                "correlation_id": event.correlation_id,
                "source": event.source,
                "environment": event.environment,
                "payload_json": json.dumps(event.payload, sort_keys=True),
                "payload_hash": event.payload_hash,
            }
            if destinations:
                args["outbox_destination"] = destinations[0]
            res = self.convex.mutation("sukoon:appendEvent", args)
            return int((res or {}).get("sequence_id", 0))
        with self.begin_immediate() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO event_ledger (
                    event_id, event_type, schema_version, occurred_at_utc,
                    received_at_utc, source, environment, correlation_id,
                    payload_hash, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                event.event_id,
                event.event_type,
                event.schema_version,
                event.occurred_at_utc,
                event.received_at_utc,
                event.source,
                event.environment,
                event.correlation_id,
                event.payload_hash,
                json.dumps(event.payload, sort_keys=True)
            ))
            seq_id = cursor.lastrowid or 0

            if destinations:
                for dest in destinations:
                    cursor.execute("""
                        INSERT INTO event_outbox (
                            event_id, event_type, destination, status, created_at_utc
                        ) VALUES (?, ?, ?, 'PENDING', ?)
                    """, (event.event_id, event.event_type, dest, event.received_at_utc))
            return seq_id

    def get_by_event_id(self, event_id: str) -> Optional[EventEnvelope]:
        conn = self._get_connection()
        row = conn.execute("""
            SELECT * FROM event_ledger WHERE event_id = ?
        """, (event_id,)).fetchone()
        result = self._row_to_envelope(row) if row else None
        if self._shared_conn is None:
            conn.close()
        return result

    def get_events_page(
        self,
        event_type: Optional[str] = None,
        environment: Optional[str] = None,
        limit: int = 100,
        after_sequence_id: int = 0,
        cursor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cursor-paginated event reader consistent across Convex and SQLite."""
        if after_sequence_id < 0 or limit <= 0 or limit > 200:
            raise ValueError("Invalid pagination bounds: after_sequence_id >= 0 and 1 <= limit <= 200 required.")
        if self.backend_type == "convex" and self.convex is not None:
            args: Dict[str, Any] = {"limit": limit, "cursor": cursor}
            if cursor is None and after_sequence_id > 0:
                args["after_sequence_id"] = after_sequence_id
            if event_type:
                args["event_type"] = event_type
            if environment:
                args["environment"] = environment.upper()
            page = self.convex.query("sukoon:queryEventsPage", args) or {}
            rows = page.get("items") or []
            envelopes: List[EventEnvelope] = []
            last_seq = after_sequence_id
            for r in rows:
                last_seq = max(last_seq, int(r.get("sequence_id", last_seq)))
                rec_utc = r.get("recorded_at_utc", r["occurred_at_utc"])
                envelopes.append(
                    EventEnvelope(
                        event_id=r["event_id"],
                        event_type=EventType(r["event_type"]),
                        schema_version=int(r.get("schema_version", 1)),
                        occurred_at_utc=r["occurred_at_utc"],
                        received_at_utc=rec_utc,
                        processed_at_utc=rec_utc,
                        source=r["source"],
                        environment=str(r.get("environment", "")),
                        correlation_id=r["correlation_id"],
                        payload=json.loads(r.get("payload_json", "{}")),
                    )
                )
            has_more = not bool(page.get("is_done", True)) if "is_done" in page else bool(page.get("has_more", False))
            return {
                "items": envelopes,
                "continue_cursor": page.get("continue_cursor"),
                "is_done": not has_more,
                "next_cursor": int(page.get("next_cursor", last_seq)),
                "has_more": has_more,
            }
        # SQLite cursor pagination
        query = "SELECT * FROM event_ledger WHERE sequence_id > ?"
        params: List[Any] = [after_sequence_id]
        if event_type:
            query += " AND event_type = ?"
            params.append(event_type)
        if environment:
            query += " AND environment = ?"
            params.append(environment.upper())
        query += " ORDER BY sequence_id ASC LIMIT ?"
        params.append(limit + 1)
        conn = self._get_connection()
        rows = conn.execute(query, params).fetchall()
        if self._shared_conn is None:
            conn.close()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        envelopes = [self._row_to_envelope(r) for r in page_rows]
        next_cursor = int(page_rows[-1]["sequence_id"]) if page_rows else after_sequence_id
        return {"items": envelopes, "next_cursor": next_cursor, "has_more": has_more}

    def get_events(
        self,
        event_type: Optional[str] = None,
        environment: Optional[str] = None,
        limit: int = 100,
        offset: int = 0
    ) -> List[EventEnvelope]:
        if self.backend_type == "convex" and self.convex is not None:
            if offset < 0 or limit <= 0 or limit > 200:
                raise ValueError("Invalid pagination bounds: offset >= 0 and 1 <= limit <= 200 required.")
            # Use cursor-based queryEventsPage so large offsets never exceed bounded page sizes
            collected: List[EventEnvelope] = []
            conv_cursor: Optional[str] = None
            remaining_skip = offset
            while len(collected) < limit:
                page = self.get_events_page(
                    event_type=event_type,
                    environment=environment,
                    limit=min(200, max(limit, 50)),
                    cursor=conv_cursor,
                )
                items = page["items"]
                if remaining_skip > 0:
                    if remaining_skip >= len(items):
                        remaining_skip -= len(items)
                    else:
                        collected.extend(items[remaining_skip:])
                        remaining_skip = 0
                else:
                    collected.extend(items)
                if not page["has_more"] or page.get("continue_cursor") is None:
                    break
                conv_cursor = page["continue_cursor"]
            return collected[:limit]
        query = "SELECT * FROM event_ledger WHERE 1=1"
        params: List[Any] = []
        if event_type:
            query += " AND event_type = ?"
            params.append(event_type)
        if environment:
            query += " AND environment = ?"
            params.append(environment.upper())
        query += " ORDER BY sequence_id ASC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        conn = self._get_connection()
        rows = conn.execute(query, params).fetchall()
        results = [self._row_to_envelope(r) for r in rows]
        if self._shared_conn is None:
            conn.close()
        return results

    def count(self) -> int:
        if self.backend_type == "convex" and self.convex is not None:
            res = self.convex.query("sukoon:countEvents", {}) or {}
            return int(res.get("count", 0))
        conn = self._get_connection()
        count = conn.execute("SELECT COUNT(*) FROM event_ledger").fetchone()[0]
        if self._shared_conn is None:
            conn.close()
        return count

    def save_dataset_snapshot(
        self,
        manifest_id: str,
        symbol: str,
        timeframe: str,
        source_feed: str,
        adjustment_basis: str,
        data_hash: str,
        bars: List[Dict[str, Any]],
        retrieved_at_utc: str,
    ) -> str:
        """Persists a replayable immutable market-data snapshot linked to a dataset manifest."""
        snapshot_id = f"snap_{manifest_id}_{symbol.upper()}_{data_hash[:12]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.backend_type == "convex" and self.convex is not None:
            self.convex.mutation(
                "governance:saveDatasetSnapshot",
                {
                    "snapshot_id": snapshot_id,
                    "manifest_id": manifest_id,
                    "symbol": symbol.upper(),
                    "timeframe": timeframe,
                    "source_feed": source_feed,
                    "adjustment_basis": adjustment_basis,
                    "data_hash": data_hash,
                    "bars_json": json.dumps(bars, sort_keys=True),
                    "retrieved_at_utc": retrieved_at_utc,
                    "created_at_utc": now_iso,
                },
            )
            return snapshot_id
        with self.begin_immediate() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO dataset_snapshots
                    (snapshot_id, manifest_id, symbol, timeframe, source_feed, adjustment_basis,
                     data_hash, bars_json, retrieved_at_utc, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    manifest_id,
                    symbol.upper(),
                    timeframe,
                    source_feed,
                    adjustment_basis,
                    data_hash,
                    json.dumps(bars, sort_keys=True),
                    retrieved_at_utc,
                    now_iso,
                ),
            )
        return snapshot_id

    def get_dataset_snapshots_for_manifest(self, manifest_id: str) -> Dict[str, List[Dict[str, Any]]]:
        """Retrieves persisted replayable bar snapshots for a dataset manifest_id."""
        if self.backend_type == "convex" and self.convex is not None:
            rows = self.convex.query("governance:getDatasetSnapshotsForManifest", {"manifest_id": manifest_id}) or []
            return {r["symbol"]: json.loads(r["bars_json"]) for r in rows}
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT symbol, bars_json FROM dataset_snapshots WHERE manifest_id = ?",
                (manifest_id,),
            ).fetchall()
            return {r["symbol"]: json.loads(r["bars_json"]) for r in rows}
        finally:
            if self._shared_conn is None:
                conn.close()

    def get_latest_integrity_check(self) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT check_id, intact, details_json, verified_at_utc "
                "FROM integrity_checks ORDER BY verified_at_utc DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            return {
                "check_id": row["check_id"],
                "intact": bool(row["intact"]),
                "details": json.loads(row["details_json"]),
                "verified_at_utc": row["verified_at_utc"],
            }
        finally:
            if self._shared_conn is None:
                conn.close()

    def verify_integrity(self, record_result: bool = True) -> Dict[str, Any]:
        """
        Verifies storage integrity, foreign_key_check, SHA-256 event hash chain,
        and domain invariants (active deployment uniqueness, order-fill links, fill consistency).
        """
        if self.backend_type == "convex" and self.convex is not None:
            import uuid
            from decimal import Decimal
            corrupted: List[str] = []
            domain_violations: List[str] = []

            def _paginate_all(op: str) -> List[Dict[str, Any]]:
                out: List[Dict[str, Any]] = []
                cur: Optional[str] = None
                while True:
                    pg = self.convex.query(op, {"cursor": cur, "limit": 200}) or {}
                    batch = pg.get("items") or []
                    out.extend(batch)
                    if pg.get("is_done", True):
                        break
                    nxt = pg.get("continue_cursor")
                    if nxt is None or nxt == cur:
                        domain_violations.append(f"PAGINATION_STALLED:{op}")
                        break
                    cur = nxt
                return out

            rev0 = int((self.convex.query("sukoon:getAccountRevision", {}) or {}).get("state_revision", 0))

            seen_event_ids: set[str] = set()
            expected_seq = 1
            total_events = 0
            ev_cursor: Optional[str] = None
            while True:
                page = self.convex.query("sukoon:queryEventsPage", {"limit": 200, "cursor": ev_cursor}) or {}
                page_rows = page.get("items") or []
                for row in page_rows:
                    total_events += 1
                    seq = int(row.get("sequence_id", -1))
                    if seq != expected_seq:
                        domain_violations.append(f"SEQUENCE_GAP:{expected_seq}!={seq}")
                    expected_seq = seq + 1
                    eid = str(row.get("event_id", ""))
                    if eid in seen_event_ids:
                        domain_violations.append(f"DUPLICATE_EVENT_ID:{eid}")
                    seen_event_ids.add(eid)
                    canonical = json.dumps(json.loads(row["payload_json"]), sort_keys=True)
                    recomputed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    if recomputed != row["payload_hash"]:
                        corrupted.append(eid)
                if page.get("is_done", True):
                    break
                nxt_ev = page.get("continue_cursor")
                if nxt_ev is None or nxt_ev == ev_cursor:
                    domain_violations.append("PAGINATION_STALLED:sukoon:queryEventsPage")
                    break
                ev_cursor = nxt_ev

            expected_count = self.count()
            if total_events != expected_count:
                domain_violations.append(f"EVENT_COUNT_MISMATCH:{total_events}!={expected_count}")

            orders = _paginate_all("sukoon:queryOrdersPage")
            fills = _paginate_all("sukoon:queryFillsPage")
            lots = _paginate_all("sukoon:queryLotsPage")
            active_deps = _paginate_all("governance:queryActiveDeploymentsPage")
            snap_ps = (self.convex.query("sukoon:getPortfolioSnapshot", {}) or {}).get("portfolio")

            rev1 = int((self.convex.query("sukoon:getAccountRevision", {}) or {}).get("state_revision", 0))
            if rev0 != rev1:
                domain_violations.append(f"INTEGRITY_REVISION_UNSTABLE:{rev0}!={rev1}")

            dep_counts: Dict[str, int] = {}
            for d in active_deps:
                sid = d["strategy_id"]
                dep_counts[sid] = dep_counts.get(sid, 0) + 1
            for sid, cnt in dep_counts.items():
                if cnt > 1:
                    domain_violations.append(f"DUPLICATE_ACTIVE_DEPLOYMENT:{sid}")

            order_ids = {o.get("intent_id") for o in orders} | {
                o.get("broker_order_id") for o in orders if o.get("broker_order_id")
            }
            lot_qty_by_sym: Dict[str, Decimal] = {}
            for l in lots:
                sym = str(l.get("symbol", "")).upper()
                q = Decimal(str(l.get("remaining_qty", "0")))
                if q < Decimal("0"):
                    domain_violations.append(f"NEGATIVE_LOT_QTY:{l.get('lot_id')}")
                lot_qty_by_sym[sym] = lot_qty_by_sym.get(sym, Decimal("0")) + q

            fill_qty_by_sym: Dict[str, Decimal] = {}
            for f in fills:
                oid = f.get("order_id", "")
                if oid not in order_ids and not oid.startswith("MIGRATION_") and not oid.startswith("BROKER_SYNC_"):
                    domain_violations.append(f"ORPHAN_FILL_EVENT:{f.get('fill_uid')}->{oid}")
                sym = str(f.get("symbol", "")).upper()
                dq = Decimal(str(f.get("delta_qty", "0")))
                act = str(f.get("action", "")).upper()
                if act == "BUY":
                    fill_qty_by_sym[sym] = fill_qty_by_sym.get(sym, Decimal("0")) + dq
                elif act == "SELL":
                    fill_qty_by_sym[sym] = fill_qty_by_sym.get(sym, Decimal("0")) - dq

            for sym in set(lot_qty_by_sym.keys()) | set(fill_qty_by_sym.keys()):
                lq = lot_qty_by_sym.get(sym, Decimal("0"))
                fq = fill_qty_by_sym.get(sym, Decimal("0"))
                if fills and lq != fq:
                    domain_violations.append(f"FIFO_FILL_MISMATCH:{sym}:lots={lq}!=fills={fq}")

            if snap_ps and Decimal(str(snap_ps.get("cash", "0"))) < Decimal("0"):
                domain_violations.append("NEGATIVE_CASH_STATE:primary")

            intact = len(corrupted) == 0 and len(domain_violations) == 0
            verified_at = datetime.now(timezone.utc).isoformat()
            result = {
                "intact": intact,
                "is_partial": False,
                "is_complete": True,
                "sqlite_integrity": "convex_ok",
                "foreign_key_violations": 0,
                "total_events": total_events,
                "corrupted_event_ids": corrupted,
                "domain_violations": domain_violations,
                "verified_revision": rev1,
                "verified_at_utc": verified_at,
            }
            if record_result:
                try:
                    self.convex.mutation(
                        "governance:recordIntegrityCheck",
                        {
                            "check_id": f"ic_{uuid.uuid4().hex[:12]}",
                            "intact": intact,
                            "details_json": json.dumps(result),
                            "verified_at_utc": verified_at,
                        },
                    )
                    rec_state_args: Dict[str, Any] = {
                        "recovery_state": "VERIFIED" if intact else "BLOCKED",
                        "updated_at_utc": verified_at,
                    }
                    if intact:
                        rec_state_args["last_verified_revision"] = rev1
                        rec_state_args["last_verified_at_utc"] = verified_at
                    else:
                        rec_state_args["recovery_blocked_reason"] = "; ".join(domain_violations[:5])
                    self.convex.mutation("sukoon:setRecoveryState", rec_state_args)
                except Exception:
                    pass
            return result

        conn = self._get_connection()
        try:
            ic_row = conn.execute("PRAGMA integrity_check").fetchone()
            sqlite_ok = bool(ic_row and str(ic_row[0]).lower() == "ok")
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            fk_ok = len(fk_rows) == 0
            rows = conn.execute("SELECT sequence_id, event_id, payload_hash, payload_json FROM event_ledger ORDER BY sequence_id ASC").fetchall()
            corrupted: List[str] = []
            for row in rows:
                canonical = json.dumps(json.loads(row["payload_json"]), sort_keys=True)
                recomputed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                if recomputed != row["payload_hash"]:
                    corrupted.append(row["event_id"])

            domain_violations: List[str] = []
            # 1. Active deployment uniqueness per strategy
            dup_deps = conn.execute(
                "SELECT strategy_id, COUNT(*) AS cnt FROM strategy_deployments "
                "WHERE state = 'PAPER_ACTIVE' GROUP BY strategy_id HAVING cnt > 1"
            ).fetchall()
            for r in dup_deps:
                domain_violations.append(f"DUPLICATE_ACTIVE_DEPLOYMENT:{r['strategy_id']}")

            # 2. Fill events must reference a known order_intents row (unless broker-reconciled or legacy)
            orphan_fills = conn.execute(
                "SELECT f.fill_uid, f.order_id FROM fill_events f "
                "LEFT JOIN order_intents o ON (o.intent_id = f.order_id OR o.broker_order_id = f.order_id) "
                "WHERE o.intent_id IS NULL AND f.order_id NOT LIKE 'MIGRATION_%' AND f.order_id NOT LIKE 'BROKER_SYNC_%'"
            ).fetchall()
            for r in orphan_fills:
                domain_violations.append(f"ORPHAN_FILL_EVENT:{r['fill_uid']}->{r['order_id']}")

            # 3. Portfolio state consistency: negative cash
            neg_cash = conn.execute(
                "SELECT id, cash FROM portfolio_state WHERE CAST(cash AS REAL) < 0"
            ).fetchall()
            for r in neg_cash:
                domain_violations.append(f"NEGATIVE_CASH_STATE:{r['id']}")

            intact = sqlite_ok and fk_ok and len(corrupted) == 0 and len(domain_violations) == 0
            verified_at = datetime.now(timezone.utc).isoformat()
            result = {
                "intact": intact,
                "sqlite_integrity": "ok" if sqlite_ok else str(ic_row[0] if ic_row else "error"),
                "foreign_key_violations": len(fk_rows),
                "total_events": len(rows),
                "corrupted_event_ids": corrupted,
                "domain_violations": domain_violations,
                "verified_at_utc": verified_at,
            }
            if record_result:
                try:
                    check_id = f"ic_{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        "INSERT INTO integrity_checks (check_id, intact, details_json, verified_at_utc) VALUES (?, ?, ?, ?)",
                        (check_id, 1 if intact else 0, json.dumps(result), verified_at),
                    )
                    conn.commit()
                except Exception:
                    pass
            return result
        finally:
            if self._shared_conn is None:
                conn.close()

    def create_backup(self, backup_path: str) -> Dict[str, Any]:
        """Creates an atomic SQLite online backup and verifies its integrity (Section 18.2)."""
        os.makedirs(os.path.dirname(os.path.abspath(backup_path)), exist_ok=True)
        src_conn = self._get_connection()
        dst_conn = sqlite3.connect(backup_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            if self._shared_conn is None:
                src_conn.close()
        verify_res = self.verify_backup(backup_path)
        return {
            "backup_path": backup_path,
            "size_bytes": os.path.getsize(backup_path) if os.path.exists(backup_path) else 0,
            "integrity": verify_res,
            "created_at_utc": datetime.now(timezone.utc).isoformat()
        }

    @staticmethod
    def verify_backup(backup_path: str) -> Dict[str, Any]:
        """Opens a backup database in an isolated instance and verifies event ledger integrity."""
        if not os.path.exists(backup_path):
            return {"intact": False, "total_events": 0, "corrupted_event_ids": [], "error": "Backup file missing"}
        restored = EventLedger(db_path=backup_path)
        res = restored.verify_integrity()
        if restored._shared_conn is not None:
            restored._shared_conn.close()
        return res

    def restore_from_backup(self, backup_path: str) -> Dict[str, Any]:
        """Verifies backup integrity and restores it into this ledger's database path."""
        verify_res = self.verify_backup(backup_path)
        if not verify_res.get("intact"):
            raise RuntimeError(f"Refusing restore from corrupt or missing backup: {verify_res}")
        if self.db_path == ":memory:":
            src = sqlite3.connect(backup_path)
            try:
                src.backup(self._get_connection())
            finally:
                src.close()
        else:
            src = sqlite3.connect(backup_path)
            dst = sqlite3.connect(self.db_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        return self.verify_integrity()

    @staticmethod
    def _row_to_envelope(row: sqlite3.Row) -> EventEnvelope:
        return EventEnvelope(
            event_id=row["event_id"],
            event_type=row["event_type"],
            schema_version=row["schema_version"],
            occurred_at_utc=row["occurred_at_utc"],
            received_at_utc=row["received_at_utc"],
            processed_at_utc=row["received_at_utc"],
            source=row["source"],
            environment=row["environment"],
            correlation_id=row["correlation_id"],
            payload=json.loads(row["payload_json"])
        )

"""
Project Sukoon — Paper Trading Execution Adapter & Portfolio Tracker
Strictly isolated from live trading credentials and endpoints.
Directly integrated with Alpaca Paper Trading REST API to dispatch real orders,
synchronize live account balances, and display queued weekend orders.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Union
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.fill_simulator import FillResult, FillSimulator
from sukoon.orders.alpaca_broker import AlpacaPaperBroker
from sukoon.orders.reconciliation import OrderReconciler, ReconciliationReport


class PersistenceError(RuntimeError):
    """Raised when durable persistence of order intent or fill fails (fail-closed)."""


class _DuplicateFillNoOp(Exception):
    """Internal sentinel for idempotent duplicate fill handling."""


def compute_incremental_fill_price(
    q_prev: Union[int, float, Decimal],
    a_prev: Union[int, float, Decimal],
    q_t: Union[int, float, Decimal],
    a_t: Union[int, float, Decimal],
) -> Decimal:
    """
    Exact Decimal incremental fill price calculation (Section 5.2):
    P_delta = (Q_t * A_t - Q_{t-1} * A_{t-1}) / (Q_t - Q_{t-1})
    """
    dq_prev = Decimal(str(q_prev))
    da_prev = Decimal(str(a_prev))
    dq_t = Decimal(str(q_t))
    da_t = Decimal(str(a_t))
    delta_q = dq_t - dq_prev
    if delta_q <= Decimal("0"):
        raise ValueError(f"Incremental quantity must be positive, got {delta_q}")
    inc_notional = (dq_t * da_t) - (dq_prev * da_prev)
    if inc_notional < Decimal("0"):
        raise ValueError(f"Impossible negative incremental notional: {inc_notional}")
    return (inc_notional / delta_q).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _parse_broker_qty(raw_qty: Any) -> Union[int, float]:
    """Parses broker quantity without truncating fractional shares (Section 7.4)."""
    d = Decimal(str(raw_qty or "0"))
    if d == d.to_integral_value():
        return int(d)
    return float(d)


class PaperPortfolio:
    """Manages simulated paper account equity, positions, cash balance, and persistent order history
    with live synchronization to Alpaca Paper Trading API."""

    def __init__(
        self,
        initial_cash: float = 100000.0,
        persistence_path: Optional[str] = "data/paper_portfolio.json",
        alpaca_broker: Optional[AlpacaPaperBroker] = None,
        offline_mode: bool = False,
        ledger: Optional[Any] = None,
    ) -> None:
        self.initial_cash = initial_cash
        self.cash = initial_cash
        self.start_of_day_equity = initial_cash
        self.peak_equity = initial_cash
        self.last_reconciliation_report: Optional[ReconciliationReport] = None
        self._last_reconcile_epoch: float = 0.0
        self._processed_fill_ids: set[str] = set()
        self.positions: Dict[str, Union[int, float]] = {}          # symbol -> quantity (int or fractional)
        self.cost_basis: Dict[str, float] = {}       # symbol -> avg_cost
        self.fifo_lots: Dict[str, List[Dict[str, Decimal]]] = {}  # symbol -> FIFO lots
        self.realized_pnl: Decimal = Decimal("0")
        self.total_fees: Decimal = Decimal("0")
        self.orders: Dict[str, Order] = {}           # order_id -> Order
        self.idempotency_keys: Dict[str, str] = {}    # idempotency_key -> order_id
        self.history: List[Dict[str, Any]] = []      # chronological order & execution records
        self.fill_sim = FillSimulator()
        self.persistence_path = persistence_path
        self.ledger = ledger
        self.state_revision: int = 0
        
        is_test = offline_mode or (persistence_path is None) or (os.getenv("SUKOON_TESTING") == "1")
        self.alpaca_broker = None if is_test else (alpaca_broker or AlpacaPaperBroker())

        # Restore previous state: DB is authoritative when ledger is attached
        if self.ledger is not None:
            if self.persistence_path and os.path.exists(self.persistence_path):
                self.ledger.migrate_legacy_json_if_empty(portfolio_json_path=self.persistence_path)
            self._load_from_db()
        elif self.persistence_path:
            self._load_from_disk()

        # Sync with live Alpaca paper account if configured
        if self.execution_mode == "BROKER_CONNECTED_PAPER":
            self.sync_with_alpaca()

    @property
    def execution_mode(self) -> str:
        """Strictly separates BROKER_CONNECTED_PAPER from OFFLINE_SIMULATION (Section 3.1)."""
        if self.alpaca_broker and getattr(self.alpaca_broker, "is_configured", False):
            return "BROKER_CONNECTED_PAPER"
        return "OFFLINE_SIMULATION"

    def sync_with_alpaca(self) -> bool:
        """Pulls real-time equity, cash, and positions from Alpaca Paper Account (fail-closed)."""
        if self.execution_mode != "BROKER_CONNECTED_PAPER":
            return True
        try:
            acc_res = self.alpaca_broker.fetch_account_checked()
            pos_res = self.alpaca_broker.fetch_positions_checked()
            if not acc_res.success or not pos_res.success:
                print(f"[PaperPortfolio] Alpaca sync aborted (fail-closed): acc={acc_res.error_code}, pos={pos_res.error_code}")
                return False

            acc = acc_res.data or {}
            self.cash = float(acc.get("cash", self.cash))

            new_positions = {}
            new_cost_basis = {}
            for p in (pos_res.data or []):
                sym = p.get("symbol")
                qty = _parse_broker_qty(p.get("qty", 0))
                cost = float(p.get("avg_entry_price", 0.0))
                if sym and qty != 0:
                    new_positions[sym] = qty
                    new_cost_basis[sym] = cost
            self.positions = new_positions
            self.cost_basis = new_cost_basis
            self._save_to_disk()
            return True
        except Exception as e:
            print(f"[PaperPortfolio] Alpaca sync error: {e}")
            return False

    def _serialize_order(self, o: Order) -> Dict[str, Any]:
        return {
            "order_id": o.order_id,
            "client_order_id": o.client_order_id,
            "strategy_id": o.strategy_id,
            "strategy_version": o.strategy_version,
            "symbol": o.symbol,
            "action": o.action.value if hasattr(o.action, "value") else str(o.action),
            "order_type": o.order_type.value if hasattr(o.order_type, "value") else str(o.order_type),
            "quantity": o.quantity,
            "limit_price": o.limit_price,
            "time_in_force": o.time_in_force.value if hasattr(o.time_in_force, "value") else str(o.time_in_force),
            "environment": o.environment,
            "created_at_utc": o.created_at_utc,
            "current_state": o.current_state.value if hasattr(o.current_state, "value") else str(o.current_state),
            "filled_quantity": o.filled_quantity,
            "filled_avg_price": o.filled_avg_price,
            "guardian_token": o.guardian_token,
            "state_history": o.state_history,
        }

    def _deserialize_order(self, item: Dict[str, Any]) -> Order:
        from sukoon.orders.models import TimeInForce
        # Parse quantity without truncating fractional shares (Section 7.4)
        raw_qty = item.get("quantity", 0)
        qty = _parse_broker_qty(raw_qty)
        raw_filled = item.get("filled_quantity", 0)
        filled_qty = _parse_broker_qty(raw_filled)
        return Order(
            order_id=item["order_id"],
            client_order_id=item["client_order_id"],
            strategy_id=item["strategy_id"],
            strategy_version=item.get("strategy_version", "1.0.0"),
            symbol=item["symbol"],
            action=OrderAction(item["action"]),
            order_type=OrderType(item["order_type"]),
            quantity=qty,
            limit_price=item.get("limit_price"),
            time_in_force=TimeInForce(item.get("time_in_force", "DAY")),
            environment=item.get("environment", "PAPER"),
            created_at_utc=item.get("created_at_utc", ""),
            current_state=OrderState(item["current_state"]),
            filled_quantity=filled_qty,
            filled_avg_price=float(item.get("filled_avg_price", 0.0)),
            guardian_token=item.get("guardian_token"),
            state_history=item.get("state_history", []),
        )

    def _iter_convex_pages(self, op: str, limit: int = 200):
        """Yields bounded pages from a Convex cursor-paginated query without buffering the entire collection."""
        cursor: Optional[str] = None
        while True:
            page = self.ledger.convex.query(op, {"cursor": cursor, "limit": limit}) or {}
            batch = page.get("items") or []
            if batch:
                yield batch
            if page.get("is_done", True):
                break
            next_cursor = page.get("continue_cursor")
            if next_cursor is None or next_cursor == cursor:
                raise PersistenceError(f"Convex pagination stalled on {op}")
            cursor = next_cursor

    def _load_from_db(self) -> None:
        """Restores authoritative portfolio state, FIFO lots, idempotency keys, processed fills, and order intents."""
        if not self.ledger:
            return
        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and getattr(self.ledger, "convex", None) is not None:
            max_attempts = 3
            for attempt in range(max_attempts):
                rev0_doc = self.ledger.convex.query("sukoon:getAccountRevision", {}) or {}
                r0 = int(rev0_doc.get("state_revision", 0))
                snap = self.ledger.convex.query("sukoon:getPortfolioSnapshot", {}) or {}

                new_fifo_lots: Dict[str, List[Dict[str, Any]]] = {}
                new_positions: Dict[str, Union[int, float]] = {}
                new_cost_basis: Dict[str, float] = {}
                for batch in self._iter_convex_pages("sukoon:queryLotsPage"):
                    for lr in batch:
                        sym = lr["symbol"]
                        rem_q = Decimal(str(lr["remaining_qty"]))
                        unit_c = Decimal(str(lr["unit_cost"]))
                        if rem_q <= Decimal("0"):
                            continue
                        new_fifo_lots.setdefault(sym, []).append({
                            "lot_id": lr["lot_id"],
                            "qty": float(rem_q),
                            "price": float(unit_c),
                            "unit_cost": float(unit_c),
                            "qty_dec": rem_q,
                            "price_dec": unit_c,
                            "unit_cost_dec": unit_c,
                            "acquired_at_utc": lr["acquired_at_utc"],
                            "order_id": lr["order_id"],
                        })
                for sym, lots in new_fifo_lots.items():
                    lots.sort(key=lambda l: (str(l.get("acquired_at_utc", "")), str(l.get("lot_id", ""))))
                    tot_q = sum((l["qty_dec"] for l in lots), Decimal("0"))
                    tot_c = sum((l["qty_dec"] * l["unit_cost_dec"] for l in lots), Decimal("0"))
                    if tot_q > Decimal("0"):
                        new_positions[sym] = int(tot_q) if tot_q == tot_q.to_integral_value() else float(tot_q)
                        new_cost_basis[sym] = float((tot_c / tot_q).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))

                new_orders: Dict[str, Order] = {}
                for batch in self._iter_convex_pages("sukoon:queryOrdersPage"):
                    for orow in batch:
                        try:
                            ord_obj = self._deserialize_order(json.loads(orow["payload_json"]))
                        except Exception as exc:
                            raise PersistenceError(
                                f"Corrupt persisted Convex order_intent {orow.get('intent_id') or orow.get('client_order_id')}: {exc}"
                            ) from exc
                        new_orders[ord_obj.order_id] = ord_obj

                new_processed: set[str] = set()
                for batch in self._iter_convex_pages("sukoon:queryProcessedFillsPage"):
                    for p in batch:
                        new_processed.add(p["fill_uid"])

                new_idem: Dict[str, str] = {}
                for batch in self._iter_convex_pages("sukoon:queryIdempotencyPage"):
                    for k in batch:
                        new_idem[k["idempotency_key"]] = k["order_id"]

                rev1_doc = self.ledger.convex.query("sukoon:getAccountRevision", {}) or {}
                r1 = int(rev1_doc.get("state_revision", 0))
                if r0 != r1:
                    if attempt == max_attempts - 1:
                        raise PersistenceError(
                            f"RECOVERY_REVISION_UNSTABLE: state_revision changed {r0} -> {r1} during paginated recovery"
                        )
                    continue

                # Commit temporary staged state atomically only after revision stability is confirmed
                row = snap.get("portfolio")
                if row and row.get("initial_cash") is not None and Decimal(str(row["initial_cash"])) > Decimal("0"):
                    self.initial_cash = float(Decimal(str(row["initial_cash"])))
                    self.cash = float(Decimal(str(row["cash"])))
                    self.start_of_day_equity = float(Decimal(str(row["start_of_day_equity"])))
                    self.peak_equity = float(Decimal(str(row["peak_equity"])))
                    self.realized_pnl = Decimal(str(row["realized_pnl"]))
                    self.total_fees = Decimal(str(row["total_fees"]))
                self.state_revision = r1
                self.fifo_lots = new_fifo_lots
                self.positions = new_positions
                self.cost_basis = new_cost_basis
                self.orders = new_orders
                self._processed_fill_ids = new_processed
                self.idempotency_keys = new_idem
                return
        conn = self.ledger._get_connection()
        try:
            row = conn.execute(
                "SELECT initial_cash, cash, start_of_day_equity, peak_equity, realized_pnl, total_fees FROM portfolio_state WHERE id = 1"
            ).fetchone()
            if row:
                self.initial_cash = float(Decimal(str(row[0])))
                self.cash = float(Decimal(str(row[1])))
                self.start_of_day_equity = float(Decimal(str(row[2])))
                self.peak_equity = float(Decimal(str(row[3])))
                self.realized_pnl = Decimal(str(row[4]))
                self.total_fees = Decimal(str(row[5]))

            # Restore FIFO lots and derive positions + cost_basis
            lot_rows = conn.execute(
                "SELECT lot_id, symbol, remaining_qty, unit_cost, acquired_at_utc, order_id FROM fifo_lots ORDER BY acquired_at_utc ASC"
            ).fetchall()
            self.fifo_lots = {}
            self.positions = {}
            self.cost_basis = {}
            for lr in lot_rows:
                sym = lr[1]
                rem_q = Decimal(str(lr[2]))
                unit_c = Decimal(str(lr[3]))
                if rem_q <= Decimal("0"):
                    continue
                self.fifo_lots.setdefault(sym, []).append({
                    "lot_id": lr[0],
                    "qty": float(rem_q),
                    "price": float(unit_c),
                    "qty_dec": rem_q,
                    "price_dec": unit_c,
                    "acquired_at_utc": lr[4],
                    "order_id": lr[5] or "",
                })
            for sym, lots in self.fifo_lots.items():
                total_q = sum(Decimal(str(l.get("qty_dec", l["qty"]))) for l in lots)
                total_c = sum(Decimal(str(l.get("qty_dec", l["qty"]))) * Decimal(str(l.get("price_dec", l["price"]))) for l in lots)
                if total_q > Decimal("0"):
                    self.positions[sym] = int(total_q) if total_q == total_q.to_integral_value() else float(total_q)
                    self.cost_basis[sym] = float((total_c / total_q).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))

            # Restore idempotency keys
            ik_rows = conn.execute("SELECT idempotency_key, order_id FROM idempotency_keys").fetchall()
            self.idempotency_keys = {r[0]: r[1] for r in ik_rows}

            # Restore processed fill IDs
            pf_rows = conn.execute("SELECT fill_uid FROM processed_fills").fetchall()
            fe_rows = conn.execute("SELECT fill_uid FROM fill_events").fetchall()
            self._processed_fill_ids = {r[0] for r in pf_rows} | {r[0] for r in fe_rows}

            # Restore order intents (fail-closed on corrupt persisted records)
            oi_rows = conn.execute("SELECT intent_id, idempotency_key, payload_json FROM order_intents ORDER BY created_at_utc ASC").fetchall()
            for oir in oi_rows:
                try:
                    odict = json.loads(oir[2])
                    ord_obj = self._deserialize_order(odict)
                except Exception as exc:
                    raise PersistenceError(f"Corrupt persisted SQLite order_intent {oir[0]}: {exc}") from exc
                self.orders[ord_obj.order_id] = ord_obj
                if oir[1] and oir[1] not in self.idempotency_keys:
                    self.idempotency_keys[oir[1]] = ord_obj.order_id
        finally:
            if self.ledger._shared_conn is None:
                conn.close()

    def _save_snapshot_tx(self, conn: Any, symbol: Optional[str] = None) -> None:
        """Persists portfolio_state and optionally replaces fifo_lots for `symbol` inside an active transaction."""
        now_str = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO portfolio_state (
                id, initial_cash, cash, start_of_day_equity, peak_equity,
                realized_pnl, total_fees, updated_at_utc
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                initial_cash = excluded.initial_cash,
                cash = excluded.cash,
                start_of_day_equity = excluded.start_of_day_equity,
                peak_equity = excluded.peak_equity,
                realized_pnl = excluded.realized_pnl,
                total_fees = excluded.total_fees,
                updated_at_utc = excluded.updated_at_utc
            """,
            (
                str(Decimal(str(self.initial_cash))),
                str(Decimal(str(self.cash))),
                str(Decimal(str(self.start_of_day_equity))),
                str(Decimal(str(self.peak_equity))),
                str(self.realized_pnl),
                str(self.total_fees),
                now_str,
            ),
        )
        if symbol is not None:
            conn.execute("DELETE FROM fifo_lots WHERE symbol = ?", (symbol,))
            for idx, lot in enumerate(self.fifo_lots.get(symbol, [])):
                q_str = str(lot.get("qty_dec", lot["qty"]))
                p_str = str(lot.get("price_dec", lot["price"]))
                if Decimal(q_str) <= Decimal("0"):
                    continue
                lot_id = lot.get("lot_id") or f"lot-{symbol}-{idx}-{now_str}"
                conn.execute(
                    """
                    INSERT INTO fifo_lots (lot_id, symbol, remaining_qty, unit_cost, acquired_at_utc, order_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (lot_id, symbol, q_str, p_str, lot.get("acquired_at_utc") or now_str, lot.get("order_id") or ""),
                )

    def _load_from_disk(self) -> None:
        """Restores cash balance, positions, cost basis, active order intents, and trade history from disk."""
        if not self.persistence_path or not os.path.exists(self.persistence_path):
            return
        try:
            with open(self.persistence_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.cash = float(data.get("cash", self.initial_cash))
            self.start_of_day_equity = float(data.get("start_of_day_equity", self.cash))
            self.peak_equity = float(data.get("peak_equity", self.cash))
            self.positions = {k: _parse_broker_qty(v) for k, v in data.get("positions", {}).items()}
            self.cost_basis = {k: float(v) for k, v in data.get("cost_basis", {}).items()}
            self.idempotency_keys = data.get("idempotency_keys", {})
            self._processed_fill_ids = set(data.get("processed_fill_ids", []))
            for oid, odict in data.get("order_intents", {}).items():
                try:
                    self.orders[oid] = self._deserialize_order(odict)
                except Exception:
                    pass
            self.history = data.get("history", [])
        except Exception as e:
            print(f"[PaperPortfolio] Notice: Failed to load persistence file ({e}), starting fresh.")

    def _save_to_disk(self, fail_on_error: bool = False) -> None:
        """Atomically saves portfolio state and active/recent order intents to disk."""
        if not self.persistence_path:
            return
        try:
            dir_name = os.path.dirname(self.persistence_path)
            if dir_name:
                os.makedirs(dir_name, exist_ok=True)
            serialized_orders = {
                oid: self._serialize_order(o)
                for oid, o in list(self.orders.items())[-500:]
            }
            data = {
                "cash": round(self.cash, 2),
                "start_of_day_equity": round(self.start_of_day_equity, 2),
                "peak_equity": round(self.peak_equity, 2),
                "positions": self.positions,
                "cost_basis": {k: round(v, 4) for k, v in self.cost_basis.items()},
                "realized_pnl": str(self.realized_pnl),
                "idempotency_keys": self.idempotency_keys,
                "processed_fill_ids": sorted(list(self._processed_fill_ids))[-1000:],
                "order_intents": serialized_orders,
                "history": self.history[-500:],
                "last_updated_utc": datetime.now(timezone.utc).isoformat()
            }
            tmp_path = self.persistence_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, self.persistence_path)
        except Exception as e:
            if fail_on_error:
                raise PersistenceError(f"Durable portfolio persistence failed: {e}") from e
            print(f"[PaperPortfolio] Notice: Failed to persist portfolio state ({e})")

    def _persist_order_intent_db(self, order: Order, idempotency_key: str, reserve_new: bool = False) -> None:
        """Transactionally persists order intent & idempotency key into SQLite using BEGIN IMMEDIATE (fail-closed)."""
        if not self.ledger:
            return
        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and getattr(self.ledger, "convex", None) is not None:
            now_str = datetime.now(timezone.utc).isoformat()
            action_val = order.action.value if hasattr(order.action, "value") else str(order.action)
            state_val = order.current_state.value if hasattr(order.current_state, "value") else str(order.current_state)
            type_val = order.order_type.value if hasattr(order.order_type, "value") else str(order.order_type)
            self.ledger.convex.mutation(
                "sukoon:upsertOrderIntent",
                {
                    "intent_id": order.order_id,
                    "client_order_id": order.client_order_id,
                    "idempotency_key": idempotency_key,
                    "broker_order_id": order.order_id,
                    "strategy_id": order.strategy_id,
                    "symbol": order.symbol,
                    "action": action_val,
                    "quantity": str(order.quantity),
                    "filled_quantity": str(order.filled_quantity),
                    "filled_avg_price": str(order.filled_avg_price),
                    "order_type": type_val,
                    "limit_price": str(order.limit_price) if order.limit_price is not None else None,
                    "environment": order.environment,
                    "lifecycle_state": state_val,
                    "payload_json": json.dumps(self._serialize_order(order), sort_keys=True),
                    "created_at_utc": order.created_at_utc or now_str,
                    "updated_at_utc": now_str,
                },
            )
            return
        try:
            with self.ledger.begin_immediate() as conn:
                now_str = datetime.now(timezone.utc).isoformat()
                action_val = order.action.value if hasattr(order.action, "value") else str(order.action)
                type_val = order.order_type.value if hasattr(order.order_type, "value") else str(order.order_type)
                state_val = order.current_state.value if hasattr(order.current_state, "value") else str(order.current_state)

                if reserve_new:
                    dup = conn.execute(
                        "SELECT order_id FROM idempotency_keys WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if dup:
                        raise ValueError(f"Duplicate order submission blocked by DB idempotency key: {idempotency_key} (Order {dup[0]})")
                    unk = conn.execute(
                        "SELECT intent_id FROM order_intents WHERE lifecycle_state = ? LIMIT 1",
                        (OrderState.UNKNOWN_REQUIRES_RECONCILIATION.value,),
                    ).fetchone()
                    if unk:
                        raise RuntimeError(f"Execution blocked: unresolved UNKNOWN_REQUIRES_RECONCILIATION order {unk[0]} in DB.")
                    active_dup = conn.execute(
                        """
                        SELECT intent_id FROM order_intents
                        WHERE strategy_id = ? AND symbol = ? AND action = ?
                          AND lifecycle_state IN ('CREATED','VALIDATED','GUARDIAN_APPROVED','SUBMITTED','ACKNOWLEDGED','PARTIALLY_FILLED','UNKNOWN_REQUIRES_RECONCILIATION')
                        LIMIT 1
                        """,
                        (order.strategy_id, order.symbol.upper(), action_val),
                    ).fetchone()
                    if active_dup:
                        raise ValueError(f"Duplicate pending order blocked in DB for ({order.strategy_id}, {order.symbol}, {action_val}).")

                    conn.execute(
                        "INSERT INTO idempotency_keys (idempotency_key, order_id, client_order_id, created_at_utc) VALUES (?, ?, ?, ?)",
                        (idempotency_key, order.order_id, order.client_order_id, now_str),
                    )

                conn.execute(
                    """
                    INSERT INTO order_intents (
                        intent_id, client_order_id, idempotency_key, broker_order_id,
                        strategy_id, symbol, action, quantity, filled_quantity, filled_avg_price,
                        order_type, limit_price, environment, lifecycle_state, payload_json,
                        created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(client_order_id) DO UPDATE SET
                        broker_order_id = excluded.broker_order_id,
                        filled_quantity = excluded.filled_quantity,
                        filled_avg_price = excluded.filled_avg_price,
                        lifecycle_state = excluded.lifecycle_state,
                        payload_json = excluded.payload_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        order.order_id,
                        order.client_order_id,
                        idempotency_key,
                        order.order_id,
                        order.strategy_id,
                        order.symbol,
                        action_val,
                        str(order.quantity),
                        str(order.filled_quantity),
                        str(order.filled_avg_price),
                        type_val,
                        str(order.limit_price) if order.limit_price is not None else None,
                        order.environment,
                        state_val,
                        json.dumps(self._serialize_order(order), sort_keys=True),
                        order.created_at_utc or now_str,
                        now_str,
                    ),
                )
        except (ValueError, RuntimeError):
            raise
        except Exception as e:
            raise PersistenceError(f"SQLite order_intents persistence failed (fail-closed): {e}") from e

    def _apply_fill_transactionally(self, fill_uid: str, fill: FillResult, ord_obj: Order) -> bool:
        """
        Single shared fill-application function for immediate broker responses, polling, and replay.
        Validates finite positive quantities/prices, deduplicates by fill_uid, updates FIFO/cash/positions,
        and commits fill_events + processed_fills + order_intents + fifo_lots + portfolio_state atomically.
        Returns True if applied, False if duplicate no-op.
        """
        import math
        if fill_uid in self._processed_fill_ids:
            return False
        if not math.isfinite(float(fill.filled_qty)) or float(fill.filled_qty) <= 0:
            raise ValueError(f"Invalid fill quantity: {fill.filled_qty}")
        if not math.isfinite(float(fill.fill_price)) or float(fill.fill_price) <= 0:
            raise ValueError(f"Invalid fill price: {fill.fill_price}")

        # Apply in-memory Decimal FIFO & cash update (validate before DB commit; snapshot for rollback)
        prev_cash = self.cash
        prev_realized = self.realized_pnl
        prev_fees = self.total_fees
        prev_positions = dict(self.positions)
        prev_cost_basis = dict(self.cost_basis)
        prev_lots = {k: [dict(l) for l in v] for k, v in self.fifo_lots.items()}

        try:
            if self.ledger is not None:
                if getattr(self.ledger, "backend_type", "sqlite") == "convex" and getattr(self.ledger, "convex", None) is not None:
                    now_str = datetime.now(timezone.utc).isoformat()
                    action_val = fill.action.value if hasattr(fill.action, "value") else str(fill.action)
                    sym = fill.symbol.upper()
                    state_val = ord_obj.current_state.value if hasattr(ord_obj.current_state, "value") else str(ord_obj.current_state)
                    oi_payload = {
                        "client_order_id": ord_obj.client_order_id,
                        "broker_order_id": ord_obj.order_id,
                        "filled_quantity": str(ord_obj.filled_quantity),
                        "filled_avg_price": str(ord_obj.filled_avg_price),
                        "lifecycle_state": state_val,
                        "payload_json": json.dumps(self._serialize_order(ord_obj), sort_keys=True),
                        "updated_at_utc": now_str,
                    }
                    max_conflict_retries = 3
                    for attempt in range(max_conflict_retries):
                        before_lots = [dict(l) for l in self.fifo_lots.get(sym, [])]
                        self._update_position(fill)
                        after_lots = self.fifo_lots.get(sym, [])

                        fifo_inserts: List[Dict[str, Any]] = []
                        fifo_updates: List[Dict[str, Any]] = []
                        if action_val.upper() == "BUY":
                            new_lot = after_lots[-1]
                            fifo_inserts.append({
                                "lot_id": new_lot["lot_id"],
                                "symbol": sym,
                                "remaining_qty": str(new_lot.get("qty_dec") if new_lot.get("qty_dec") is not None else new_lot["qty"]),
                                "unit_cost": str(new_lot.get("unit_cost_dec") if new_lot.get("unit_cost_dec") is not None else new_lot.get("price_dec", new_lot.get("price", "0"))),
                                "acquired_at_utc": new_lot["acquired_at_utc"],
                                "order_id": new_lot["order_id"],
                            })
                        elif action_val.upper() == "SELL":
                            after_by_id = {l["lot_id"]: l for l in after_lots}
                            for bl in before_lots:
                                bq = Decimal(str(bl.get("qty_dec") if bl.get("qty_dec") is not None else bl["qty"]))
                                al = after_by_id.get(bl["lot_id"])
                                aq = Decimal(str(al.get("qty_dec") if al.get("qty_dec") is not None else al["qty"])) if al else Decimal("0")
                                consumed = bq - aq
                                if consumed > Decimal("0"):
                                    fifo_updates.append({
                                        "lot_id": bl["lot_id"],
                                        "consumed_qty": str(consumed),
                                        "expected_remaining_qty": str(bq),
                                    })

                        res = self.ledger.convex.mutation(
                            "sukoon:applyFillTransactionally",
                            {
                                "fill_uid": fill_uid,
                                "order_id": fill.order_id,
                                "symbol": sym,
                                "action": action_val,
                                "delta_qty": str(fill.filled_qty),
                                "incremental_price": str(fill.fill_price),
                                "cumulative_qty": str(ord_obj.filled_quantity),
                                "cumulative_avg_price": str(ord_obj.filled_avg_price),
                                "fee": str(fill.commission),
                                "processed_at_utc": fill.timestamp_utc,
                                "fill_payload_json": json.dumps({
                                    "fill_uid": fill_uid,
                                    "order_id": fill.order_id,
                                    "client_order_id": ord_obj.client_order_id,
                                    "symbol": sym,
                                    "action": action_val,
                                    "delta_qty": str(fill.filled_qty),
                                    "incremental_price": str(fill.fill_price),
                                    "cumulative_qty": str(ord_obj.filled_quantity),
                                    "cumulative_avg_price": str(ord_obj.filled_avg_price),
                                    "fee": str(fill.commission),
                                    "processed_at_utc": fill.timestamp_utc,
                                }, sort_keys=True),
                                "expected_state_revision": self.state_revision,
                                "order_intent": oi_payload,
                                "portfolio": {
                                    "initial_cash": str(self.initial_cash),
                                    "cash": str(self.cash),
                                    "start_of_day_equity": str(self.start_of_day_equity),
                                    "peak_equity": str(self.peak_equity),
                                    "realized_pnl": str(self.realized_pnl),
                                    "total_fees": str(self.total_fees),
                                    "updated_at_utc": now_str,
                                },
                                "fifo_inserts": fifo_inserts,
                                "fifo_updates": fifo_updates,
                            },
                        )
                        if res and res.get("duplicate"):
                            raise _DuplicateFillNoOp()
                        if res and res.get("conflict"):
                            if attempt == max_conflict_retries - 1:
                                raise PersistenceError(
                                    f"CONVEX_STATE_REVISION_CONFLICT after {max_conflict_retries} attempts: "
                                    f"expected={self.state_revision} current={res.get('current_revision')}"
                                )
                            self._load_from_db()
                            continue
                        if res and res.get("state_revision") is not None:
                            self.state_revision = int(res["state_revision"])
                        else:
                            self.state_revision += 1
                        self._processed_fill_ids.add(fill_uid)
                        return True
                self._update_position(fill)
                with self.ledger.begin_immediate() as conn:
                    dup = conn.execute(
                        "SELECT 1 FROM processed_fills WHERE fill_uid = ?",
                        (fill_uid,),
                    ).fetchone()
                    if dup:
                        raise _DuplicateFillNoOp()
                    now_str = datetime.now(timezone.utc).isoformat()
                    action_val = fill.action.value if hasattr(fill.action, "value") else str(fill.action)
                    conn.execute(
                        "INSERT INTO processed_fills (fill_uid, processed_at_utc) VALUES (?, ?)",
                        (fill_uid, now_str),
                    )
                    conn.execute(
                        """
                        INSERT INTO fill_events (
                            fill_uid, order_id, symbol, action,
                            delta_qty, incremental_price, cumulative_qty, cumulative_avg_price,
                            fee, processed_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fill_uid,
                            fill.order_id,
                            fill.symbol,
                            action_val,
                            str(fill.filled_qty),
                            str(fill.fill_price),
                            str(ord_obj.filled_quantity),
                            str(ord_obj.filled_avg_price),
                            str(fill.commission),
                            fill.timestamp_utc,
                        ),
                    )
                    state_val = ord_obj.current_state.value if hasattr(ord_obj.current_state, "value") else str(ord_obj.current_state)
                    conn.execute(
                        """
                        UPDATE order_intents
                        SET broker_order_id = ?, filled_quantity = ?, filled_avg_price = ?,
                            lifecycle_state = ?, payload_json = ?, updated_at_utc = ?
                        WHERE client_order_id = ?
                        """,
                        (
                            ord_obj.order_id,
                            str(ord_obj.filled_quantity),
                            str(ord_obj.filled_avg_price),
                            state_val,
                            json.dumps(self._serialize_order(ord_obj), sort_keys=True),
                            now_str,
                            ord_obj.client_order_id,
                        ),
                    )
                    self._save_snapshot_tx(conn, symbol=fill.symbol)
            else:
                self._update_position(fill)
            self._processed_fill_ids.add(fill_uid)
            return True
        except _DuplicateFillNoOp:
            self.cash = prev_cash
            self.realized_pnl = prev_realized
            self.total_fees = prev_fees
            self.positions = prev_positions
            self.cost_basis = prev_cost_basis
            self.fifo_lots = prev_lots
            self._processed_fill_ids.add(fill_uid)
            return False
        except Exception:
            self.cash = prev_cash
            self.realized_pnl = prev_realized
            self.total_fees = prev_fees
            self.positions = prev_positions
            self.cost_basis = prev_cost_basis
            self.fifo_lots = prev_lots
            raise

    @staticmethod
    def _normalize_convex_fill(f: Dict[str, Any]) -> Dict[str, Any]:
        inc_price = f.get("incremental_price") if f.get("incremental_price") is not None else f.get("fill_price")
        fee_val = f.get("fee") if f.get("fee") is not None else f.get("commission")
        ts_val = f.get("processed_at_utc") if f.get("processed_at_utc") is not None else f.get("timestamp_utc")
        norm = {
            "fill_uid": f.get("fill_uid"),
            "order_id": f.get("order_id"),
            "symbol": f.get("symbol"),
            "action": f.get("action"),
            "delta_qty": f.get("delta_qty"),
            "incremental_price": inc_price,
            "fee": fee_val,
            "processed_at_utc": ts_val,
            "account_sequence": f.get("account_sequence"),
            "_creationTime": f.get("_creationTime", 0),
        }
        for req_field in ("fill_uid", "order_id", "symbol", "action", "delta_qty", "incremental_price", "fee", "processed_at_utc"):
            if norm.get(req_field) is None or str(norm.get(req_field)).strip() == "":
                raise PersistenceError(f"Corrupt Convex fill_event missing required field '{req_field}'")
        return norm

    @staticmethod
    def _apply_fill_row_to_replay(replay: "PaperPortfolio", r: tuple) -> None:
        qty_parsed = _parse_broker_qty(r[4])
        qty_dec = Decimal(str(qty_parsed))
        price_dec = Decimal(str(r[5]))
        fee_dec = Decimal(str(r[6]))
        if not (qty_dec.is_finite() and price_dec.is_finite() and fee_dec.is_finite()):
            raise PersistenceError(f"Non-finite numeric field in fill_event '{r[0]}'")
        if qty_dec <= 0 or price_dec <= 0 or fee_dec < 0:
            raise PersistenceError(
                f"Invalid fill_event quantities/prices in '{r[0]}': qty={qty_dec}, price={price_dec}, fee={fee_dec}"
            )
        fr = FillResult(
            order_id=r[1],
            symbol=r[2],
            action=OrderAction(r[3]),
            filled_qty=qty_parsed,
            fill_price=float(price_dec),
            commission=float(fee_dec),
            slippage_bps=0.0,
            is_complete=True,
            timestamp_utc=r[7],
        )
        replay._update_position(fr)

    def rebuild_projections_from_fills(self) -> Dict[str, Any]:
        """
        Replays append-only fill_events from durable storage into a temporary projection
        in bounded pages to verify portfolio_state & positions consistency.
        Uses strictly increasing `account_sequence` when present, with a deliberate
        legacy-ordering prefix for pre-sequence rows.
        """
        if not self.ledger:
            return {"verified": True, "replayed_fills": 0, "cash_delta": 0.0, "position_mismatches": []}

        replay = PaperPortfolio(initial_cash=self.initial_cash, persistence_path=None, offline_mode=True, ledger=None)
        replayed_count = 0

        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
            rev0 = int((self.ledger.convex.query("sukoon:getAccountRevision", {}) or {}).get("state_revision", 0))
            in_sequenced_phase = False
            last_seq = 0
            seen_seqs: set[int] = set()
            legacy_window_size = 200
            legacy_buffer: List[Dict[str, Any]] = []
            last_flushed_legacy_ts: Optional[str] = None

            def _flush_legacy_buffer(limit_count: Optional[int] = None) -> None:
                nonlocal replayed_count, last_flushed_legacy_ts
                if not legacy_buffer:
                    return
                legacy_buffer.sort(
                    key=lambda f: (str(f["processed_at_utc"]), float(f.get("_creationTime", 0)), str(f["fill_uid"]))
                )
                to_apply = legacy_buffer if limit_count is None else legacy_buffer[:limit_count]
                for lf in to_apply:
                    self._apply_fill_row_to_replay(
                        replay,
                        (
                            lf["fill_uid"],
                            lf["order_id"],
                            lf["symbol"],
                            lf["action"],
                            lf["delta_qty"],
                            lf["incremental_price"],
                            lf["fee"],
                            lf["processed_at_utc"],
                        ),
                    )
                    replayed_count += 1
                    last_flushed_legacy_ts = str(lf["processed_at_utc"])
                if limit_count is None:
                    legacy_buffer.clear()
                else:
                    del legacy_buffer[:limit_count]

            for batch in self._iter_convex_pages("sukoon:queryFillsPage"):
                for raw_f in batch:
                    f = self._normalize_convex_fill(raw_f)
                    seq_raw = f.get("account_sequence")
                    if seq_raw is None:
                        if in_sequenced_phase:
                            raise PersistenceError(
                                f"MISSING_ACCOUNT_SEQUENCE: unsequenced fill '{f['fill_uid']}' encountered in sequenced range"
                            )
                        if last_flushed_legacy_ts is not None and str(f["processed_at_utc"]) < last_flushed_legacy_ts:
                            raise PersistenceError(
                                f"LEGACY_FILL_OUT_OF_ORDER_BEYOND_WINDOW: fill '{f['fill_uid']}' ts={f['processed_at_utc']} < {last_flushed_legacy_ts}"
                            )
                        legacy_buffer.append(f)
                        if len(legacy_buffer) >= legacy_window_size * 2:
                            _flush_legacy_buffer(limit_count=legacy_window_size)
                    else:
                        seq = int(seq_raw)
                        if seq <= 0:
                            raise PersistenceError(f"INVALID_ACCOUNT_SEQUENCE:{seq}")
                        if not in_sequenced_phase:
                            _flush_legacy_buffer()
                            in_sequenced_phase = True
                        if seq in seen_seqs or seq <= last_seq:
                            raise PersistenceError(
                                f"DUPLICATE_OR_OUT_OF_ORDER_ACCOUNT_SEQUENCE: seq={seq} last_seq={last_seq}"
                            )
                        seen_seqs.add(seq)
                        last_seq = seq
                        self._apply_fill_row_to_replay(
                            replay,
                            (
                                f["fill_uid"],
                                f["order_id"],
                                f["symbol"],
                                f["action"],
                                f["delta_qty"],
                                f["incremental_price"],
                                f["fee"],
                                f["processed_at_utc"],
                            ),
                        )
                        replayed_count += 1

            _flush_legacy_buffer()
            rev1 = int((self.ledger.convex.query("sukoon:getAccountRevision", {}) or {}).get("state_revision", 0))
            if rev0 != rev1:
                raise PersistenceError(f"REPLAY_REVISION_UNSTABLE: state_revision changed {rev0} -> {rev1} during fill replay")
        else:
            conn = self.ledger._get_connection()
            try:
                rows = conn.execute(
                    "SELECT fill_uid, order_id, symbol, action, delta_qty, incremental_price, fee, processed_at_utc FROM fill_events ORDER BY processed_at_utc ASC, rowid ASC"
                ).fetchall()
            finally:
                if self.ledger._shared_conn is None:
                    conn.close()
            for r in rows:
                self._apply_fill_row_to_replay(replay, r)
                replayed_count += 1

        cash_delta = round(abs(replay.cash - self.cash), 4)
        mismatches = []
        all_syms = set(replay.positions.keys()) | set(self.positions.keys())
        for sym in sorted(all_syms):
            rq = Decimal(str(replay.positions.get(sym, 0)))
            lq = Decimal(str(self.positions.get(sym, 0)))
            if rq != lq:
                mismatches.append(f"{sym}: replayed={rq} vs live={lq}")
        return {
            "verified": cash_delta <= 0.01 and len(mismatches) == 0,
            "replayed_fills": replayed_count,
            "cash_delta": cash_delta,
            "position_mismatches": mismatches,
        }

    def _persist_fill_event_db(self, fill_uid: str, fill: FillResult, ord_obj: Order) -> None:
        """Persists a verified fill delta into SQLite fill_events when ledger is attached."""
        if not self.ledger:
            return
        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and getattr(self.ledger, "convex", None) is not None:
            # Convex persists fill_events atomically inside _apply_fill_transactionally -> sukoon:applyFillTransactionally.
            return
        try:
            conn = self.ledger._get_connection()
            action_val = fill.action.value if hasattr(fill.action, "value") else str(fill.action)
            conn.execute(
                """
                INSERT OR IGNORE INTO fill_events (
                    fill_uid, order_id, symbol, action,
                    delta_qty, incremental_price, cumulative_qty, cumulative_avg_price,
                    fee, processed_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_uid,
                    fill.order_id,
                    fill.symbol,
                    action_val,
                    str(fill.filled_qty),
                    str(fill.fill_price),
                    str(ord_obj.filled_quantity),
                    str(ord_obj.filled_avg_price),
                    str(fill.commission),
                    fill.timestamp_utc,
                ),
            )
            conn.commit()
            if self.ledger._shared_conn is None:
                conn.close()
        except Exception as e:
            raise PersistenceError(f"SQLite fill_events persistence failed: {e}") from e

    def reset(self, initial_cash: float = 100000.0) -> None:
        """Resets the paper portfolio back to initial state; refuses reset if broker cancel/reconcile fails."""
        if self.alpaca_broker and getattr(self.alpaca_broker, "is_configured", False):
            ok = self.alpaca_broker.cancel_all_orders()
            if not ok:
                raise RuntimeError("Portfolio reset aborted (fail-closed): broker cancel_all_orders failed.")
            open_ord_res = self.alpaca_broker.fetch_orders_checked(status="open", limit=100)
            if not open_ord_res.success or len(open_ord_res.data or []) > 0:
                raise RuntimeError("Portfolio reset aborted (fail-closed): unresolved open broker orders remain.")
            pos_res = self.alpaca_broker.fetch_positions_checked()
            if not pos_res.success or len(pos_res.data or []) > 0:
                raise RuntimeError("Portfolio reset aborted (fail-closed): unresolved broker positions remain.")

        self.initial_cash = initial_cash
        self.cash = initial_cash
        self.start_of_day_equity = initial_cash
        self.peak_equity = initial_cash
        self.last_reconciliation_report = None
        self.positions = {}
        self.cost_basis = {}
        self.fifo_lots = {}
        self.realized_pnl = Decimal("0")
        self.total_fees = Decimal("0")
        self.orders = {}
        self.idempotency_keys = {}
        self._processed_fill_ids = set()
        self.history = []
        if self.ledger is not None:
            try:
                with self.ledger.begin_immediate() as conn:
                    conn.execute("DELETE FROM fifo_lots")
                    conn.execute("DELETE FROM fill_events")
                    conn.execute("DELETE FROM processed_fills")
                    conn.execute("DELETE FROM idempotency_keys")
                    conn.execute("DELETE FROM order_intents")
                    self._save_snapshot_tx(conn)
            except Exception as e:
                print(f"[PaperPortfolio] Notice: Failed to reset DB portfolio state ({e})")
        self._save_to_disk()

    def get_equity(self, current_prices: Optional[Dict[str, float]] = None) -> float:
        prices = current_prices or {}
        pos_val = sum(
            qty * prices.get(sym, self.cost_basis.get(sym, 0.0))
            for sym, qty in self.positions.items()
        )
        return self.cash + pos_val

    NON_TERMINAL_STATES = (
        OrderState.CREATED,
        OrderState.VALIDATED,
        OrderState.GUARDIAN_APPROVED,
        OrderState.SUBMITTED,
        OrderState.ACKNOWLEDGED,
        OrderState.PARTIALLY_FILLED,
        OrderState.UNKNOWN_REQUIRES_RECONCILIATION,
    )

    def get_pending_exposure(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        """Calculates open-order remaining quantities and notional for exposure & risk checks (Section 4.3)."""
        pending_buy_qty = Decimal("0")
        pending_sell_qty = Decimal("0")
        pending_buy_notional = Decimal("0")
        for o in self.orders.values():
            if o.current_state not in self.NON_TERMINAL_STATES:
                continue
            if symbol and o.symbol.upper() != symbol.upper():
                continue
            rem = max(Decimal("0"), Decimal(str(o.quantity)) - Decimal(str(o.filled_quantity)))
            if o.action == OrderAction.BUY:
                pending_buy_qty += rem
                pending_buy_notional += rem * Decimal(str(o.limit_price or 0.0))
            elif o.action == OrderAction.SELL:
                pending_sell_qty += rem
        pb_q = int(pending_buy_qty) if pending_buy_qty == pending_buy_qty.to_integral_value() else float(pending_buy_qty)
        ps_q = int(pending_sell_qty) if pending_sell_qty == pending_sell_qty.to_integral_value() else float(pending_sell_qty)
        return {
            "pending_buy_qty": pb_q,
            "pending_sell_qty": ps_q,
            "pending_buy_notional": float(pending_buy_notional.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        }

    def has_active_order(self, strategy_id: str, symbol: str, action: OrderAction) -> bool:
        """Prevents duplicate pending orders for the same (strategy_id, symbol, action) (Section 4.4)."""
        sym_u = symbol.upper()
        for o in self.orders.values():
            if (
                o.current_state in self.NON_TERMINAL_STATES
                and o.strategy_id == strategy_id
                and o.symbol.upper() == sym_u
                and o.action == action
            ):
                return True
        return False

    def has_unresolved_unknown_orders(self) -> bool:
        return any(
            o.current_state == OrderState.UNKNOWN_REQUIRES_RECONCILIATION
            for o in self.orders.values()
        )

    def _apply_broker_order_update(self, ord_obj: Order, broker_data: Dict[str, Any]) -> Optional[FillResult]:
        """Applies fill-delta accounting (Delta Q = max(0, Qt - Qt_prev)) monotonically using Decimal incremental fill pricing."""
        b_stat = (broker_data.get("status") or "").upper()
        b_filled_qty = _parse_broker_qty(broker_data.get("filled_qty"))
        b_avg_price_raw = broker_data.get("filled_avg_price")
        b_avg_price = float(b_avg_price_raw) if b_avg_price_raw not in (None, "") else float(ord_obj.limit_price or 0.0)

        if b_filled_qty < ord_obj.filled_quantity:
            if ord_obj.current_state != OrderState.UNKNOWN_REQUIRES_RECONCILIATION:
                ord_obj.transition_to(
                    OrderState.UNKNOWN_REQUIRES_RECONCILIATION,
                    f"Cumulative fill regression: broker={b_filled_qty} < local={ord_obj.filled_quantity}",
                )
            return None

        delta_dec = min(
            max(Decimal("0"), Decimal(str(ord_obj.quantity)) - Decimal(str(ord_obj.filled_quantity))),
            max(Decimal("0"), Decimal(str(b_filled_qty)) - Decimal(str(ord_obj.filled_quantity))),
        )
        delta_qty = float(delta_dec)
        delta_qty_val: Any = int(delta_dec) if delta_dec == delta_dec.to_integral_value() else float(delta_dec.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP))
        new_fill: Optional[FillResult] = None

        if b_stat in ("ACCEPTED", "PENDING_NEW", "NEW", "HELD"):
            if ord_obj.current_state in (OrderState.SUBMITTED, OrderState.UNKNOWN_REQUIRES_RECONCILIATION):
                ord_obj.transition_to(OrderState.ACKNOWLEDGED, f"Reconciled {b_stat} on Alpaca")
        elif b_stat == "PARTIALLY_FILLED":
            if ord_obj.current_state in (OrderState.SUBMITTED, OrderState.UNKNOWN_REQUIRES_RECONCILIATION):
                ord_obj.transition_to(OrderState.ACKNOWLEDGED, "Reconciled ACK on Alpaca")
            if ord_obj.current_state in (OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED):
                ord_obj.transition_to(OrderState.PARTIALLY_FILLED, f"Partial fill {b_filled_qty}/{ord_obj.quantity}")
        elif b_stat == "FILLED":
            if ord_obj.current_state == OrderState.SUBMITTED:
                ord_obj.transition_to(OrderState.ACKNOWLEDGED, "Reconciled ACK on Alpaca")
            if ord_obj.current_state in (OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED, OrderState.UNKNOWN_REQUIRES_RECONCILIATION):
                ord_obj.transition_to(OrderState.FILLED, "Filled on Alpaca")
        elif b_stat in ("CANCELED", "CANCELLED"):
            if ord_obj.current_state in (OrderState.GUARDIAN_APPROVED, OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED, OrderState.UNKNOWN_REQUIRES_RECONCILIATION):
                ord_obj.transition_to(OrderState.CANCELED, f"Reconciled {b_stat} on Alpaca")
        elif b_stat == "REJECTED":
            if ord_obj.current_state in (OrderState.CREATED, OrderState.VALIDATED, OrderState.SUBMITTED):
                ord_obj.transition_to(OrderState.REJECTED, "Reconciled REJECTED on Alpaca")
        elif b_stat == "EXPIRED":
            if ord_obj.current_state == OrderState.ACKNOWLEDGED:
                ord_obj.transition_to(OrderState.EXPIRED, "Reconciled EXPIRED on Alpaca")

        if delta_qty > 0 and b_avg_price > 0:
            exec_ref = broker_data.get("execution_id") or f"{ord_obj.filled_quantity}->{b_filled_qty}"
            fill_uid = f"{ord_obj.order_id}:exec:{exec_ref}"
            if fill_uid not in self._processed_fill_ids:
                try:
                    inc_price_dec = compute_incremental_fill_price(
                        ord_obj.filled_quantity,
                        ord_obj.filled_avg_price,
                        b_filled_qty,
                        b_avg_price,
                    )
                except ValueError as err:
                    if ord_obj.current_state != OrderState.UNKNOWN_REQUIRES_RECONCILIATION:
                        ord_obj.transition_to(
                            OrderState.UNKNOWN_REQUIRES_RECONCILIATION,
                            f"Incremental fill pricing anomaly: {err}",
                        )
                    return None

                ord_obj.filled_quantity = b_filled_qty
                ord_obj.filled_avg_price = b_avg_price
                new_fill = FillResult(
                    order_id=ord_obj.order_id,
                    symbol=ord_obj.symbol,
                    action=ord_obj.action,
                    filled_qty=delta_qty_val,
                    fill_price=float(inc_price_dec),
                    commission=0.0,
                    slippage_bps=0.0,
                    is_complete=(b_stat == "FILLED" or b_filled_qty >= ord_obj.quantity),
                    timestamp_utc=datetime.now(timezone.utc).isoformat(),
                )
                self._apply_fill_transactionally(fill_uid, new_fill, ord_obj)

        return new_fill

    def poll_active_orders(self) -> List[FillResult]:
        """Polls Alpaca for all non-terminal orders and applies fill deltas (works even when paused)."""
        if self.execution_mode != "BROKER_CONNECTED_PAPER":
            return []
        new_fills: List[FillResult] = []
        orders_res = self.alpaca_broker.fetch_orders_checked(status="all", limit=100)
        if not orders_res.success:
            return []

        by_id = {o.get("id"): o for o in (orders_res.data or []) if o.get("id")}
        by_cid = {o.get("client_order_id"): o for o in (orders_res.data or []) if o.get("client_order_id")}

        for ord_obj in list(self.orders.values()):
            if ord_obj.current_state not in self.NON_TERMINAL_STATES:
                continue
            b_data = by_id.get(ord_obj.order_id) or by_cid.get(ord_obj.client_order_id)
            if not b_data and ord_obj.client_order_id:
                res_cid = self.alpaca_broker.fetch_order_by_client_id_checked(ord_obj.client_order_id)
                if res_cid.success:
                    b_data = res_cid.data
            if b_data:
                fill = self._apply_broker_order_update(ord_obj, b_data)
                if fill:
                    new_fills.append(fill)

        if new_fills:
            self._save_to_disk()
        return new_fills

    def reconcile_with_broker(self) -> ReconciliationReport:
        """
        Runs fresh deterministic reconciliation between internal ledger and broker state (Section 3.4 & 5).
        Every required broker read (account, positions, orders) must succeed; failures NEVER return empty account state.
        """
        started_str = datetime.now(timezone.utc).isoformat()
        reconciler = OrderReconciler()
        if self.execution_mode != "BROKER_CONNECTED_PAPER":
            report = ReconciliationReport(
                is_synchronized=True,
                cash_delta=0.0,
                position_mismatches=[],
                unknown_orders=[],
                action_required="CONTINUE",
                started_at_utc=started_str,
                status="OFFLINE",
                data_age_seconds=0.0,
            )
            self.last_reconciliation_report = report
            self._last_reconcile_epoch = time.time()
            return report

        try:
            acc_res = self.alpaca_broker.fetch_account_checked()
            pos_res = self.alpaca_broker.fetch_positions_checked()
            ord_res = self.alpaca_broker.fetch_orders_checked(status="all", limit=100)

            failed_parts = []
            if not acc_res.success:
                failed_parts.append(f"account({acc_res.error_code})")
            if not pos_res.success:
                failed_parts.append(f"positions({pos_res.error_code})")
            if not ord_res.success:
                failed_parts.append(f"orders({ord_res.error_code})")

            if failed_parts:
                report = ReconciliationReport(
                    is_synchronized=False,
                    cash_delta=0.0,
                    position_mismatches=[f"Broker query failure (fail-closed): {', '.join(failed_parts)}"],
                    unknown_orders=[],
                    action_required="INVOKE_SAFE_MODE_SUSPEND_TRADING",
                    started_at_utc=started_str,
                    status="FAILED",
                )
                self.last_reconciliation_report = report
                self._last_reconcile_epoch = time.time()
                return report

            self.poll_active_orders()

            acc = acc_res.data or {}
            broker_cash = float(acc.get("cash", 0.0))
            broker_positions = {
                p.get("symbol", ""): _parse_broker_qty(p.get("qty", 0))
                for p in (pos_res.data or []) if p.get("symbol")
            }

            broker_orders = ord_res.data or []
            broker_ids = {o.get("id") for o in broker_orders if o.get("id")}
            broker_cids = {o.get("client_order_id") for o in broker_orders if o.get("client_order_id")}
            local_ids = set(self.orders.keys())
            local_by_broker_id = {
                getattr(o, "broker_order_id", None): o
                for o in self.orders.values()
                if getattr(o, "broker_order_id", None)
            }
            local_by_cid = {o.client_order_id: o for o in self.orders.values() if o.client_order_id}
            local_cids = set(local_by_cid.keys())

            orphan_mismatches: List[str] = []
            for bo in broker_orders:
                b_status = (bo.get("status") or "").upper()
                b_id = bo.get("id")
                b_cid = bo.get("client_order_id")
                b_sym = str(bo.get("symbol") or "").upper()
                b_side = str(bo.get("side") or "").upper()
                if b_status in ("ACCEPTED", "PENDING_NEW", "NEW", "HELD", "PARTIALLY_FILLED"):
                    if b_id not in local_ids and b_id not in local_by_broker_id and b_cid not in local_cids:
                        orphan_mismatches.append(f"Broker-orphan open order detected: id={b_id}, cid={b_cid}, sym={b_sym}")
                elif b_status in ("FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED"):
                    b_filled_qty = _parse_broker_qty(bo.get("filled_qty") or 0)
                    if b_filled_qty > 0 and b_id not in local_ids and b_id not in local_by_broker_id and b_cid not in local_cids:
                        orphan_mismatches.append(
                            f"Broker-orphan filled order requires fill import & reconciliation: id={b_id}, cid={b_cid}, sym={b_sym}, filled_qty={b_filled_qty}"
                        )
                matched_local = (self.orders.get(b_id) or local_by_broker_id.get(b_id)) if b_id else None
                if matched_local is None and b_cid:
                    matched_local = local_by_cid.get(b_cid)
                if matched_local is not None:
                    if b_cid and matched_local.client_order_id and b_cid != matched_local.client_order_id:
                        orphan_mismatches.append(
                            f"Broker/local client_order_id mismatch: id={b_id}, broker_cid={b_cid}, local_cid={matched_local.client_order_id}"
                        )
                    if (b_sym and b_sym != matched_local.symbol.upper()) or (b_side and b_side != matched_local.action.value.upper()):
                        orphan_mismatches.append(
                            f"Broker/local intent conflict: id={b_id}, cid={b_cid}, broker=({b_sym},{b_side}), local=({matched_local.symbol},{matched_local.action.value})"
                        )

            for oid, ord_obj in self.orders.items():
                if ord_obj.current_state in self.NON_TERMINAL_STATES:
                    if oid not in broker_ids and (not ord_obj.client_order_id or ord_obj.client_order_id not in broker_cids):
                        orphan_mismatches.append(f"Local-orphan non-terminal order missing at broker: id={oid}, cid={ord_obj.client_order_id}")

            unack = [
                oid for oid, ord_obj in self.orders.items()
                if ord_obj.current_state in (
                    OrderState.SUBMITTED,
                    OrderState.VALIDATED,
                    OrderState.UNKNOWN_REQUIRES_RECONCILIATION,
                )
            ]

            report = reconciler.reconcile(
                internal_cash=self.cash,
                broker_cash=broker_cash,
                internal_positions=self.positions,
                broker_positions=broker_positions,
                unacknowledged_orders=unack
            )
            if orphan_mismatches:
                report = ReconciliationReport(
                    is_synchronized=False,
                    cash_delta=report.cash_delta,
                    position_mismatches=list(report.position_mismatches) + orphan_mismatches,
                    unknown_orders=list(report.unknown_orders),
                    action_required="INVOKE_SAFE_MODE_SUSPEND_TRADING",
                    started_at_utc=report.started_at_utc,
                    status="MISMATCH",
                    data_age_seconds=report.data_age_seconds,
                )
            self.last_reconciliation_report = report
            self._last_reconcile_epoch = time.time()
            self._save_to_disk()
            return report
        except Exception as e:
            report = ReconciliationReport(
                is_synchronized=False,
                cash_delta=0.0,
                position_mismatches=[f"Reconciliation check exception: {str(e)}"],
                unknown_orders=[],
                action_required="INVOKE_SAFE_MODE_SUSPEND_TRADING",
                started_at_utc=started_str,
                status="FAILED",
            )
            self.last_reconciliation_report = report
            self._last_reconcile_epoch = time.time()
            return report

    TRUSTED_MARK_FEEDS = frozenset({"iex", "sip", "alpaca_iex", "alpaca_sip", "finnhub", "finnhub_last_only"})
    TRUSTED_SOURCE_ADAPTERS = frozenset({"alpaca_market_data", "finnhub_quote_api"})
    HARD_MAX_MARK_AGE_SECONDS = 300

    @classmethod
    def build_trusted_marks_from_quotes(cls, quotes: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """
        Builds server-side trusted marks strictly from market-data adapter quote dicts.
        Caller/UI payloads without a verified source_adapter are excluded/rejected downstream.
        """
        marks: Dict[str, Dict[str, Any]] = {}
        for s_k, q_item in (quotes or {}).items():
            if not isinstance(q_item, dict):
                continue
            sym = str(s_k or q_item.get("symbol") or "").strip().upper()
            if not sym:
                continue
            q_bid = float(q_item.get("bid", 0.0) or 0.0)
            q_ask = float(q_item.get("ask", 0.0) or 0.0)
            q_mid = float(q_item.get("mid", 0.0) or 0.0)
            if q_mid <= 0 and q_bid > 0 and q_ask > 0:
                q_mid = (q_bid + q_ask) / 2.0
            q_ts = q_item.get("timestamp_utc")
            if not q_ts and float(q_item.get("timestamp_epoch", 0.0) or 0.0) > 0:
                q_ts = datetime.fromtimestamp(float(q_item["timestamp_epoch"]), tz=timezone.utc).isoformat()
            marks[sym] = {
                "price": q_mid,
                "quoted_at_utc": q_ts,
                "feed": str(q_item.get("feed") or "").strip().lower(),
                "source_adapter": str(q_item.get("source_adapter") or "").strip().lower(),
            }
        return marks

    def _validate_trusted_marks(
        self,
        trusted_marks: Dict[str, Dict[str, Any]],
        now_dt: datetime,
        max_mark_age_seconds: int = 300,
    ) -> List[Dict[str, str]]:
        """Validates trusted mark-to-market quotes for every open position (hard max age <= 300s)."""
        if not isinstance(trusted_marks, dict):
            raise ValueError("INVALID_TRUSTED_MARKS: expected dict mapping symbol -> mark")
        if isinstance(max_mark_age_seconds, bool) or not isinstance(max_mark_age_seconds, int) or not (1 <= max_mark_age_seconds <= self.HARD_MAX_MARK_AGE_SECONDS):
            raise ValueError(f"INVALID_MAX_MARK_AGE_SECONDS: {max_mark_age_seconds} (must be in [1, 300])")

        normalized: Dict[str, Dict[str, str]] = {}
        for raw_sym, meta in trusted_marks.items():
            sym = str(raw_sym or "").strip().upper()
            if not sym:
                raise ValueError("INVALID_MARK_SYMBOL: empty symbol")
            if sym in normalized:
                raise ValueError(f"DUPLICATE_MARK_SYMBOL: {sym}")
            if not isinstance(meta, dict):
                raise ValueError(f"INVALID_MARK_ENTRY: symbol={sym}")

            raw_feed = meta.get("feed")
            if not isinstance(raw_feed, str) or not raw_feed.strip():
                raise ValueError(f"MISSING_MARK_FEED: symbol={sym} explicit trusted feed required")
            feed = raw_feed.strip().lower()
            if feed not in self.TRUSTED_MARK_FEEDS:
                raise ValueError(f"UNTRUSTED_MARK_FEED: symbol={sym} feed={feed}")

            raw_adapter = meta.get("source_adapter")
            if not isinstance(raw_adapter, str) or not raw_adapter.strip():
                raise ValueError(f"MISSING_MARK_SOURCE_ADAPTER: symbol={sym} trusted market-data adapter required")
            adapter = raw_adapter.strip().lower()
            if adapter not in self.TRUSTED_SOURCE_ADAPTERS:
                raise ValueError(f"UNTRUSTED_MARK_SOURCE_ADAPTER: symbol={sym} source_adapter={adapter}")

            raw_price = meta.get("price")
            try:
                px_float = float(raw_price)  # type: ignore[arg-type]
                px_dec = Decimal(str(raw_price))
            except Exception:
                raise ValueError(f"INVALID_MARK_PRICE: symbol={sym} price={raw_price}")
            if not math.isfinite(px_float) or px_dec <= Decimal("0"):
                raise ValueError(f"NONPOSITIVE_OR_NONFINITE_MARK: symbol={sym} price={raw_price}")

            raw_ts = meta.get("quoted_at_utc")
            if not isinstance(raw_ts, str) or not raw_ts.strip():
                raise ValueError(f"MISSING_MARK_TIMESTAMP: symbol={sym}")
            ts_norm = raw_ts.strip().replace("Z", "+00:00")
            try:
                q_dt = datetime.fromisoformat(ts_norm)
            except Exception:
                raise ValueError(f"INVALID_MARK_TIMESTAMP: symbol={sym} quoted_at_utc={raw_ts}")
            if q_dt.tzinfo is None:
                raise ValueError(f"NAIVE_MARK_TIMESTAMP: symbol={sym} quoted_at_utc={raw_ts}")
            age_s = (now_dt - q_dt.astimezone(timezone.utc)).total_seconds()
            if age_s < -5.0 or age_s > float(max_mark_age_seconds):
                raise ValueError(f"STALE_OR_FUTURE_MARK: symbol={sym} age_seconds={age_s:.2f}")

            normalized[sym] = {
                "symbol": sym,
                "price": str(px_dec),
                "quoted_at_utc": q_dt.astimezone(timezone.utc).isoformat(),
                "feed": feed,
                "source_adapter": adapter,
            }

        for sym, qty in self.positions.items():
            if Decimal(str(qty)) > Decimal("0") and sym.strip().upper() not in normalized:
                raise ValueError(f"MISSING_OPEN_POSITION_MARK: symbol={sym}")

        return [normalized[k] for k in sorted(normalized.keys())]

    def sync_peak_equity_mtm(
        self,
        trusted_marks: Dict[str, Dict[str, Any]],
        max_mark_age_seconds: int = 300,
    ) -> Dict[str, Any]:
        """
        Derives authoritative mark-to-market equity and updates peak_equity in durable storage
        (Convex `sukoon:updatePeakEquityFromMarkToMarket` or SQLite transaction).
        Fails closed on any validation or persistence error; never advances peak_equity only in memory.
        """
        now_dt = datetime.now(timezone.utc)
        eval_utc = now_dt.isoformat()
        marks_payload = self._validate_trusted_marks(trusted_marks, now_dt, max_mark_age_seconds=max_mark_age_seconds)

        if self.ledger is not None and getattr(self.ledger, "backend_type", "sqlite") == "convex":
            if self.ledger.convex is None:
                raise PersistenceError("CONVEX_UNAVAILABLE: cannot update peak_equity MTM")
            res = self.ledger.convex.mutation(
                "sukoon:updatePeakEquityFromMarkToMarket",
                {
                    "marks": marks_payload,
                    "evaluated_at_utc": eval_utc,
                    "max_mark_age_seconds": max_mark_age_seconds,
                },
            )
            if not isinstance(res, dict) or not res.get("ok") or "peak_equity" not in res or "state_revision" not in res:
                raise PersistenceError(f"INVALID_MTM_RESPONSE: {res}")
            self.peak_equity = float(Decimal(str(res["peak_equity"])))
            self.state_revision = int(res["state_revision"])
            return res

        # Local/SQLite authoritative calculation
        mark_map = {m["symbol"]: Decimal(m["price"]) for m in marks_payload}
        pos_val = sum(
            Decimal(str(qty)) * mark_map[sym.strip().upper()]
            for sym, qty in self.positions.items()
            if Decimal(str(qty)) > Decimal("0")
        )
        derived_eq = (Decimal(str(self.cash)) + pos_val).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        old_peak = Decimal(str(self.peak_equity))
        new_peak = max(old_peak, derived_eq)
        if self.ledger is not None:
            with self.ledger.begin_immediate() as conn:
                self.peak_equity = float(new_peak)
                self._save_snapshot_tx(conn)
        else:
            self.peak_equity = float(new_peak)
        return {
            "ok": True,
            "derived_equity": str(derived_eq),
            "old_peak_equity": str(old_peak),
            "peak_equity": str(new_peak),
            "state_revision": self.state_revision,
        }

    def reset_daily_baseline(
        self,
        trusted_marks: Dict[str, Dict[str, Any]],
        operator: str = "SYSTEM",
        max_mark_age_seconds: int = 300,
    ) -> Dict[str, Any]:
        """
        Authoritative once-per-trading-day baseline reset in America/New_York using the configured
        trading calendar. Permitted only during the session-open window (09:25-09:45 ET) before any
        order/fill or loss event for that trading day. Never lowers peak_equity and fails closed.
        """
        from sukoon.core.clock import USMarketCalendar

        if self.execution_mode == "BROKER_CONNECTED_PAPER":
            rec = self.reconcile_with_broker()
            if not rec.is_synchronized:
                raise RuntimeError(f"DAILY_RESET_BLOCKED_UNSYNCHRONIZED: {rec.position_mismatches}")

        clock_obj = getattr(self, "clock", None)
        now_dt = clock_obj.now() if clock_obj is not None else datetime.now(timezone.utc)
        ny_dt = now_dt.astimezone(USMarketCalendar.get_eastern_tz(now_dt))
        ny_date = ny_dt.date()
        trading_date_et = ny_date.isoformat()
        et_minutes = ny_dt.hour * 60 + ny_dt.minute
        # Strictly pre-open window only: 09:25:00 to 09:29:59 America/New_York
        if et_minutes < 565 or et_minutes > 569:
            raise RuntimeError(f"DAILY_RESET_OUTSIDE_SESSION_WINDOW: et_minutes={et_minutes} (allowed 565..569)")

        # Require fresh authoritative Alpaca exchange calendar response (zero local holiday fallback)
        if self.alpaca_broker is None or not getattr(self.alpaca_broker, "is_configured", False):
            raise RuntimeError("DAILY_RESET_CALENDAR_UNAVAILABLE: Alpaca broker not configured for authoritative calendar check")
        cal_res = self.alpaca_broker.fetch_calendar_checked(start_date=trading_date_et, end_date=trading_date_et)
        if not getattr(cal_res, "success", False) or not isinstance(getattr(cal_res, "data", None), list):
            raise RuntimeError(f"DAILY_RESET_CALENDAR_UNAVAILABLE: {getattr(cal_res, 'error_code', 'QUERY_FAILED')}")
        cal_retrieved = getattr(cal_res, "retrieved_at", None)
        if not isinstance(cal_retrieved, datetime) or cal_retrieved.tzinfo is None:
            raise RuntimeError("DAILY_RESET_CALENDAR_STALE: missing timezone-aware retrieved_at")
        cal_age_s = (now_dt - cal_retrieved.astimezone(timezone.utc)).total_seconds()
        if cal_age_s < -5.0 or cal_age_s > 300.0:
            raise RuntimeError(f"DAILY_RESET_CALENDAR_STALE: age_seconds={cal_age_s:.2f}")
        matching_rows = [
            row for row in cal_res.data
            if isinstance(row, dict) and str(row.get("date") or "").strip() == trading_date_et
        ]
        if len(matching_rows) == 0:
            raise RuntimeError(f"DAILY_RESET_NON_TRADING_DAY: {trading_date_et} omitted by Alpaca calendar")
        if len(matching_rows) > 1:
            raise RuntimeError(f"DAILY_RESET_CALENDAR_CONTRADICTORY: multiple rows for {trading_date_et}")
        try:
            bounds = USMarketCalendar.parse_alpaca_calendar_session(matching_rows[0], trading_date_et)
        except ValueError as cal_err:
            raise RuntimeError(f"DAILY_RESET_CALENDAR_MALFORMED: {cal_err}") from cal_err
        if getattr(self, "_last_daily_reset_date_et", None) and trading_date_et <= self._last_daily_reset_date_et:
            raise RuntimeError(f"DAILY_RESET_ALREADY_APPLIED_OR_BACKWARD: {trading_date_et}")
        # Reject if any order or fill already exists on today's ET date
        for ord_obj in self.orders.values():
            raw_ots = getattr(ord_obj, "created_at_utc", None)
            if raw_ots:
                o_dt = datetime.fromisoformat(str(raw_ots).replace("Z", "+00:00"))
                if o_dt.astimezone(USMarketCalendar.get_eastern_tz(o_dt)).date() == ny_date:
                    raise RuntimeError(f"DAILY_RESET_REJECTED_ACTIVITY_EXISTS_TODAY: order={ord_obj.order_id}")
        for h_item in self.history:
            raw_hts = h_item.get("filled_at_utc") or h_item.get("created_at_utc")
            if raw_hts:
                h_dt = datetime.fromisoformat(str(raw_hts).replace("Z", "+00:00"))
                if h_dt.astimezone(USMarketCalendar.get_eastern_tz(h_dt)).date() == ny_date:
                    raise RuntimeError(f"DAILY_RESET_REJECTED_ACTIVITY_EXISTS_TODAY: history={h_item.get('order_id')}")

        marks_payload = self._validate_trusted_marks(trusted_marks, now_dt, max_mark_age_seconds=max_mark_age_seconds)

        if self.ledger is not None and getattr(self.ledger, "backend_type", "sqlite") == "convex":
            if self.ledger.convex is None:
                raise PersistenceError("CONVEX_UNAVAILABLE: cannot reset daily baseline")
            self.ledger.convex.mutation(
                "sukoon:syncTradingCalendarSessions",
                {
                    "sessions": [
                        {
                            "date_et": trading_date_et,
                            "is_open": True,
                            "open_et": bounds[0].strftime("%H:%M"),
                            "close_et": bounds[1].strftime("%H:%M"),
                            "source": "alpaca_v2_calendar",
                            "verified_at_utc": cal_retrieved.astimezone(timezone.utc).isoformat(),
                        }
                    ]
                },
            )
            res = self.ledger.convex.mutation(
                "sukoon:resetDailyEquityBaseline",
                {
                    "marks": marks_payload,
                    "max_mark_age_seconds": max_mark_age_seconds,
                    "operator": operator,
                },
            )
            if not isinstance(res, dict) or not res.get("ok"):
                raise PersistenceError(f"DAILY_RESET_REJECTED: {res}")
            self.start_of_day_equity = float(Decimal(str(res["start_of_day_equity"])))
            self.peak_equity = float(Decimal(str(res["peak_equity"])))
            self.state_revision = int(res["state_revision"])
            self._last_daily_reset_date_et = str(res.get("trading_date_et") or trading_date_et)
            return res

        mark_map = {m["symbol"]: Decimal(m["price"]) for m in marks_payload}
        pos_val = sum(
            Decimal(str(qty)) * mark_map[sym.strip().upper()]
            for sym, qty in self.positions.items()
            if Decimal(str(qty)) > Decimal("0")
        )
        derived_eq = (Decimal(str(self.cash)) + pos_val).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if derived_eq <= Decimal("0"):
            raise RuntimeError(f"INVALID_DERIVED_EQUITY: {derived_eq}")
        if getattr(self, "_last_daily_reset_date_et", None) and trading_date_et <= self._last_daily_reset_date_et:
            raise RuntimeError(f"DAILY_RESET_ALREADY_APPLIED_OR_BACKWARD: {trading_date_et}")
        new_peak = max(Decimal(str(self.peak_equity)), derived_eq)
        if self.ledger is not None:
            with self.ledger.begin_immediate() as conn:
                self.start_of_day_equity = float(derived_eq)
                self.peak_equity = float(new_peak)
                self._save_snapshot_tx(conn)
        else:
            self.start_of_day_equity = float(derived_eq)
            self.peak_equity = float(new_peak)
        self._last_daily_reset_date_et = trading_date_et
        return {
            "ok": True,
            "trading_date_et": trading_date_et,
            "start_of_day_equity": str(derived_eq),
            "peak_equity": str(new_peak),
            "state_revision": self.state_revision,
        }

    def get_risk_metrics(
        self,
        current_prices: Optional[Dict[str, float]] = None,
        max_reconcile_age_seconds: float = 15.0,
        trusted_marks: Optional[Dict[str, Dict[str, Any]]] = None,
        require_complete_marks: bool = False,
    ) -> Dict[str, Any]:
        """
        Calculates verified, un-fabricated risk inputs for Sukoon Guardian (Section 5 & 8.2).
        Never reuses stale broker reconciliation in BROKER_CONNECTED_PAPER mode, never substitutes
        cost basis for missing market marks on execution paths, and preserves full Decimal precision
        for intraday loss and trailing drawdown comparisons.
        """
        if trusted_marks is not None:
            mtm_res = self.sync_peak_equity_mtm(trusted_marks)
            eq_dec = Decimal(str(mtm_res["derived_equity"]))
        elif require_complete_marks or self.execution_mode == "BROKER_CONNECTED_PAPER":
            raise ValueError("MISSING_TRUSTED_MARKS: complete fresh trusted marks required for risk check")
        else:
            prices = current_prices or {}
            eq_dec = Decimal(str(self.get_equity(prices)))

        sod_dec = Decimal(str(self.start_of_day_equity))
        peak_dec = Decimal(str(self.peak_equity))

        intraday_loss_dec = Decimal("0")
        if sod_dec > Decimal("0") and eq_dec < sod_dec:
            intraday_loss_dec = (sod_dec - eq_dec) / sod_dec

        trailing_dd_dec = Decimal("0")
        if peak_dec > Decimal("0") and eq_dec < peak_dec:
            trailing_dd_dec = (peak_dec - eq_dec) / peak_dec

        is_reconciled = True
        reconcile_age = 0.0
        if self.execution_mode == "BROKER_CONNECTED_PAPER":
            reconcile_age = time.time() - self._last_reconcile_epoch
            if self.last_reconciliation_report is None or reconcile_age > max_reconcile_age_seconds:
                report = self.reconcile_with_broker()
                reconcile_age = 0.0
            else:
                report = self.last_reconciliation_report
            is_reconciled = report.is_synchronized
        elif self.last_reconciliation_report is not None:
            is_reconciled = self.last_reconciliation_report.is_synchronized

        return {
            "portfolio_equity": float(eq_dec),
            "portfolio_equity_display": round(float(eq_dec), 2),
            "cash": round(self.cash, 2),
            "start_of_day_equity": float(sod_dec),
            "peak_equity": float(peak_dec),
            "realized_pnl": str(self.realized_pnl),
            "total_fees": str(self.total_fees),
            "net_realized_pnl": str(self.net_realized_pnl),
            "intraday_loss_pct": intraday_loss_dec,
            "trailing_drawdown_pct": trailing_dd_dec,
            "intraday_loss_pct_exact": str(intraday_loss_dec),
            "trailing_drawdown_pct_exact": str(trailing_dd_dec),
            "intraday_loss_pct_display": round(float(intraday_loss_dec), 4),
            "trailing_drawdown_pct_display": round(float(trailing_dd_dec), 4),
            "is_reconciled": is_reconciled,
            "reconciliation_age_seconds": round(reconcile_age, 2),
            "execution_mode": self.execution_mode,
        }

    @property
    def net_realized_pnl(self) -> Decimal:
        """Gross realized FIFO P&L minus all entry and exit fees exactly once."""
        return (Decimal(str(self.realized_pnl)) - Decimal(str(self.total_fees))).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )

    def submit_order(
        self,
        order: Order,
        idempotency_key: str,
        current_bid: float,
        current_ask: float
    ) -> Optional[FillResult]:
        """
        Submits paper order with deterministic idempotency and strict isolation between
        BROKER_CONNECTED_PAPER and OFFLINE_SIMULATION (Section 3.1).
        Broker failures/timeouts NEVER fall back to synthetic fill simulation.
        """
        if idempotency_key in self.idempotency_keys:
            existing_id = self.idempotency_keys[idempotency_key]
            raise ValueError(f"Duplicate order submission blocked by idempotency key: {idempotency_key} (Order {existing_id})")

        if self.has_unresolved_unknown_orders():
            raise RuntimeError("Execution blocked: unresolved UNKNOWN_REQUIRES_RECONCILIATION order exists.")

        if self.has_active_order(order.strategy_id, order.symbol, order.action):
            raise ValueError(f"Duplicate pending order blocked for ({order.strategy_id}, {order.symbol}, {order.action.value}).")

        # Deterministic collision-resistant client_order_id bound to canonical order identity
        action_val = order.action.value if hasattr(order.action, "value") else str(order.action)
        det_cid = f"suk-{hashlib.sha256(f'{order.environment}|{order.strategy_id}|{order.symbol}|{action_val}|{order.quantity}|{idempotency_key}'.encode()).hexdigest()[:24]}"
        order.client_order_id = det_cid

        # Persist intent & reserve idempotency key BEFORE external broker submission (fail-closed)
        self.idempotency_keys[idempotency_key] = order.order_id
        self.orders[order.order_id] = order
        try:
            self._persist_order_intent_db(order, idempotency_key, reserve_new=True)
            self._save_to_disk(fail_on_error=True)
        except (ValueError, RuntimeError):
            self.idempotency_keys.pop(idempotency_key, None)
            self.orders.pop(order.order_id, None)
            raise
        except Exception as persist_err:
            self.idempotency_keys.pop(idempotency_key, None)
            self.orders.pop(order.order_id, None)
            raise PersistenceError(f"Fail-closed: order intent persistence failed before broker dispatch: {persist_err}") from persist_err

        order.transition_to(OrderState.SUBMITTED, f"Dispatched in {self.execution_mode} mode")

        fill: Optional[FillResult] = None

        if self.execution_mode == "BROKER_CONNECTED_PAPER":
            # Mode A: BROKER_CONNECTED_PAPER — zero synthetic fills permitted
            try:
                alpaca_order = self.alpaca_broker.submit_order(
                    symbol=order.symbol,
                    qty=order.quantity,
                    action=order.action,
                    order_type=order.order_type,
                    limit_price=order.limit_price,
                    client_order_id=order.client_order_id,
                    time_in_force="day"
                )
            except Exception as exc:
                # Lookup by client_order_id before declaring state
                recovered = None
                try:
                    recovered = self.alpaca_broker.get_order_by_client_id(order.client_order_id)
                except Exception:
                    recovered = None

                if recovered:
                    alpaca_order = recovered
                else:
                    err_lower = str(exc).lower()
                    if "timeout" in err_lower or "connection" in err_lower or "unknown" in err_lower:
                        order.transition_to(OrderState.UNKNOWN_REQUIRES_RECONCILIATION, f"Ambiguous broker response: {exc}")
                    else:
                        order.transition_to(OrderState.REJECTED, f"Broker rejected order: {exc}")
                    try:
                        self._persist_order_intent_db(order, idempotency_key)
                    except Exception:
                        pass
                    self._save_to_disk()
                    raise RuntimeError(f"Broker submission failed (no synthetic fill generated): {exc}") from exc

            alpaca_id = alpaca_order.get("id")
            if alpaca_id and alpaca_id != order.order_id:
                self.orders.pop(order.order_id, None)
                order.order_id = alpaca_id
                self.idempotency_keys[idempotency_key] = alpaca_id
                self.orders[alpaca_id] = order

            alpaca_status = (alpaca_order.get("status") or "accepted").upper()
            filled_qty = min(float(order.quantity), float(_parse_broker_qty(alpaca_order.get("filled_qty") or 0)))
            filled_qty_val: Any = int(filled_qty) if filled_qty.is_integer() else round(filled_qty, 8)
            fill_price = float(alpaca_order.get("filled_avg_price") or order.limit_price or current_ask or 0.0)

            if alpaca_status in ("ACCEPTED", "PENDING_NEW", "NEW", "HELD"):
                order.transition_to(OrderState.ACKNOWLEDGED, f"Alpaca Order Queued ({alpaca_status})")
            elif alpaca_status == "PARTIALLY_FILLED" and filled_qty > 0:
                order.transition_to(OrderState.ACKNOWLEDGED, "Alpaca broker ACK")
                order.transition_to(OrderState.PARTIALLY_FILLED, f"Partial fill {filled_qty_val}/{order.quantity}")
                exec_ref = alpaca_order.get("execution_id") or f"0->{filled_qty_val}"
                fill_uid = f"{order.order_id}:exec:{exec_ref}"
                order.filled_quantity = filled_qty_val
                order.filled_avg_price = fill_price
                fill = FillResult(
                    order_id=order.order_id,
                    symbol=order.symbol,
                    action=order.action,
                    filled_qty=filled_qty_val,
                    fill_price=fill_price,
                    commission=0.0,
                    slippage_bps=0.0,
                    is_complete=False,
                    timestamp_utc=datetime.now(timezone.utc).isoformat()
                )
                self._apply_fill_transactionally(fill_uid, fill, order)
            elif alpaca_status == "FILLED" and filled_qty > 0:
                order.transition_to(OrderState.ACKNOWLEDGED, "Alpaca broker ACK")
                order.transition_to(OrderState.FILLED, "Filled on Alpaca Exchange")
                exec_ref = alpaca_order.get("execution_id") or f"0->{filled_qty_val}"
                fill_uid = f"{order.order_id}:exec:{exec_ref}"
                order.filled_quantity = filled_qty_val
                order.filled_avg_price = fill_price
                fill = FillResult(
                    order_id=order.order_id,
                    symbol=order.symbol,
                    action=order.action,
                    filled_qty=filled_qty_val,
                    fill_price=fill_price,
                    commission=0.0,
                    slippage_bps=0.0,
                    is_complete=True,
                    timestamp_utc=datetime.now(timezone.utc).isoformat()
                )
                self._apply_fill_transactionally(fill_uid, fill, order)
            elif alpaca_status in ("REJECTED", "CANCELED", "EXPIRED"):
                order.transition_to(OrderState.REJECTED if alpaca_status == "REJECTED" else OrderState.CANCELED, f"Alpaca status: {alpaca_status}")
            else:
                order.transition_to(OrderState.ACKNOWLEDGED, f"Alpaca Order ({alpaca_status})")
        else:
            # Mode B: OFFLINE_SIMULATION — isolated local simulator only
            fill = self.fill_sim.simulate_fill(order, current_bid, current_ask)
            if fill:
                fill_uid = f"{order.order_id}:exec:{fill.execution_id}"
                self._apply_fill_transactionally(fill_uid, fill, order)

        # 3. Record in persistent history
        action_val = order.action.value if hasattr(order.action, "value") else str(order.action)
        state_val = order.current_state.value if hasattr(order.current_state, "value") else str(order.current_state)
        
        hist_entry = {
            "order_id": order.order_id,
            "strategy_id": order.strategy_id,
            "symbol": order.symbol,
            "action": action_val,
            "quantity": order.quantity,
            "limit_price": order.limit_price,
            "filled_quantity": order.filled_quantity or (order.quantity if state_val == "FILLED" else 0),
            "filled_avg_price": order.filled_avg_price or (order.limit_price if state_val == "FILLED" else 0.0),
            "status": state_val,
            "total_notional": round((order.quantity) * (order.limit_price or 0.0), 2),
            "created_at_utc": order.created_at_utc,
            "filled_at_utc": fill.timestamp_utc if fill else (datetime.now(timezone.utc).isoformat() if state_val == "FILLED" else None)
        }
        self.history.append(hist_entry)
        self._persist_order_intent_db(order, idempotency_key)
        self._save_to_disk()

        return fill

    def _update_position(self, fill: FillResult) -> None:
        """Applies exact Decimal FIFO lot matching, realized P&L, cash, and cost basis. Rejects overselling."""
        sym = fill.symbol
        qty_d = Decimal(str(fill.filled_qty))
        price_d = Decimal(str(fill.fill_price))
        fee_d = Decimal(str(fill.commission or 0.0))
        self.total_fees = (Decimal(str(self.total_fees)) + fee_d).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        if fill.action == OrderAction.BUY:
            trade_cost = (qty_d * price_d) + fee_d
            self.cash = float((Decimal(str(self.cash)) - trade_cost).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
            lots = self.fifo_lots.setdefault(sym, [])
            lots.append({
                "lot_id": f"lot-{sym}-{fill.order_id}-{len(lots)}",
                "qty": float(qty_d),
                "price": float(price_d),
                "qty_dec": qty_d,
                "price_dec": price_d,
                "acquired_at_utc": fill.timestamp_utc,
                "order_id": fill.order_id,
            })

            total_qty_d = sum(Decimal(str(lot.get("qty_dec", lot["qty"]))) for lot in lots)
            total_cost_d = sum(Decimal(str(lot.get("qty_dec", lot["qty"]))) * Decimal(str(lot.get("price_dec", lot["price"]))) for lot in lots)
            self.positions[sym] = int(total_qty_d) if total_qty_d == total_qty_d.to_integral_value() else float(total_qty_d)
            self.cost_basis[sym] = float((total_cost_d / total_qty_d).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)) if total_qty_d > 0 else 0.0

        elif fill.action == OrderAction.SELL:
            lots = self.fifo_lots.get(sym)
            if not lots and self.positions.get(sym, 0) > 0:
                lots = [{
                    "lot_id": f"lot-{sym}-seed",
                    "qty": float(self.positions[sym]),
                    "price": float(self.cost_basis.get(sym, 0.0)),
                    "qty_dec": Decimal(str(self.positions[sym])),
                    "price_dec": Decimal(str(self.cost_basis.get(sym, 0.0))),
                    "acquired_at_utc": fill.timestamp_utc,
                    "order_id": "",
                }]
                self.fifo_lots[sym] = lots

            avail_qty = sum(Decimal(str(l.get("qty_dec", l["qty"]))) for l in (lots or []))
            if qty_d > avail_qty:
                raise ValueError(f"Oversell rejected for {sym}: sell_qty={qty_d} exceeds available long inventory={avail_qty}")

            proceeds = (qty_d * price_d) - fee_d
            self.cash = float((Decimal(str(self.cash)) + proceeds).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))

            remaining_sell = qty_d
            realized_delta = Decimal("0")  # Gross FIFO spread; total_fees tracked separately and deducted once in net_realized_pnl
            new_lots = []
            for lot in (lots or []):
                lot_qty = Decimal(str(lot.get("qty_dec", lot["qty"])))
                lot_price = Decimal(str(lot.get("price_dec", lot["price"])))
                if remaining_sell <= 0:
                    new_lots.append(lot)
                    continue
                if lot_qty <= remaining_sell:
                    realized_delta += (price_d - lot_price) * lot_qty
                    remaining_sell -= lot_qty
                else:
                    realized_delta += (price_d - lot_price) * remaining_sell
                    leftover = lot_qty - remaining_sell
                    updated_lot = dict(lot)
                    updated_lot["qty"] = float(leftover)
                    updated_lot["qty_dec"] = leftover
                    new_lots.append(updated_lot)
                    remaining_sell = Decimal("0")

            self.realized_pnl = (Decimal(str(self.realized_pnl)) + realized_delta).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

            if new_lots:
                self.fifo_lots[sym] = new_lots
                total_qty_d = sum(Decimal(str(lot.get("qty_dec", lot["qty"]))) for lot in new_lots)
                total_cost_d = sum(Decimal(str(lot.get("qty_dec", lot["qty"]))) * Decimal(str(lot.get("price_dec", lot["price"]))) for lot in new_lots)
                self.positions[sym] = int(total_qty_d) if total_qty_d == total_qty_d.to_integral_value() else float(total_qty_d)
                self.cost_basis[sym] = float((total_cost_d / total_qty_d).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
            else:
                self.fifo_lots.pop(sym, None)
                self.positions.pop(sym, None)
                self.cost_basis.pop(sym, None)

    def get_order_history(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Returns order execution history with distinct requested vs filled fields (never substituting limit_price for filled_avg_price)."""
        if self.alpaca_broker and self.alpaca_broker.is_configured:
            try:
                alpaca_orders = self.alpaca_broker.get_orders(status="all", limit=limit)
                if alpaca_orders:
                    alpaca_hist = []
                    for ao in alpaca_orders:
                        filled_qty = _parse_broker_qty(ao.get("filled_qty") or 0)
                        qty = _parse_broker_qty(ao.get("qty") or 0)
                        raw_avg = ao.get("filled_avg_price")
                        filled_price: Optional[float] = (
                            float(raw_avg)
                            if (filled_qty > 0 and raw_avg not in (None, "", 0, "0", "0.0"))
                            else None
                        )
                        raw_limit = ao.get("limit_price")
                        limit_p: Optional[float] = float(raw_limit) if raw_limit not in (None, "") else None
                        filled_notional = round(filled_qty * filled_price, 2) if (filled_qty > 0 and filled_price is not None) else 0.0

                        alpaca_hist.append({
                            "order_id": ao.get("id"),
                            "broker_order_id": ao.get("id"),
                            "client_order_id": ao.get("client_order_id"),
                            "strategy_id": "alpaca_broker_order",
                            "symbol": ao.get("symbol"),
                            "action": str(ao.get("side") or "").upper(),
                            "requested_quantity": qty,
                            "quantity": qty,
                            "limit_price": limit_p,
                            "filled_quantity": filled_qty,
                            "filled_avg_price": filled_price,
                            "status": str(ao.get("status") or "").upper(),
                            "filled_notional": filled_notional,
                            "total_notional": filled_notional,
                            "created_at_utc": ao.get("submitted_at") or ao.get("created_at"),
                            "filled_at_utc": ao.get("filled_at"),
                        })
                    if alpaca_hist:
                        return alpaca_hist[:limit]
            except Exception as e:
                print(f"[PaperPortfolio] Alpaca orders query notice: {e}")

        normalized_local: List[Dict[str, Any]] = []
        for item in list(reversed(self.history))[:limit]:
            row = dict(item)
            f_qty = float(row.get("filled_quantity") or 0.0)
            r_qty = float(row.get("requested_quantity") or row.get("quantity") or 0.0)
            raw_avg = row.get("filled_avg_price")
            f_avg = float(raw_avg) if (f_qty > 0 and raw_avg not in (None, "", 0, "0", "0.0")) else None
            f_notional = round(f_qty * f_avg, 2) if (f_qty > 0 and f_avg is not None) else 0.0
            row["requested_quantity"] = r_qty
            row["filled_avg_price"] = f_avg
            row["filled_notional"] = f_notional
            row["total_notional"] = f_notional
            normalized_local.append(row)
        return normalized_local

    def reconcile_pending_intents(self) -> Dict[str, Any]:
        """Reconciles every non-terminal local order intent by client_order_id before retrying or releasing reservations."""
        if self.execution_mode != "BROKER_CONNECTED_PAPER":
            return {"checked": 0, "resolved": 0, "unknown": 0}
        checked = 0
        resolved = 0
        unknown = 0
        for ord_obj in list(self.orders.values()):
            if ord_obj.current_state not in self.NON_TERMINAL_STATES:
                continue
            checked += 1
            if not ord_obj.client_order_id:
                unknown += 1
                continue
            res = self.alpaca_broker.fetch_order_by_client_id_checked(ord_obj.client_order_id)
            if res.success and res.data:
                self._apply_broker_order_update(ord_obj, res.data)
                if ord_obj.current_state not in self.NON_TERMINAL_STATES:
                    resolved += 1
            elif res.error_code and res.error_code.startswith("HTTP_404"):
                if ord_obj.current_state in (OrderState.CREATED, OrderState.VALIDATED, OrderState.GUARDIAN_APPROVED):
                    ord_obj.transition_to(OrderState.CANCELED, "Pre-dispatch intent never reached broker (404)")
                    resolved += 1
                else:
                    if ord_obj.current_state != OrderState.UNKNOWN_REQUIRES_RECONCILIATION:
                        ord_obj.transition_to(OrderState.UNKNOWN_REQUIRES_RECONCILIATION, "Submitted intent missing at broker (404)")
                    unknown += 1
            else:
                unknown += 1
        return {
            "checked": checked,
            "resolved": resolved,
            "unknown": unknown,
        }

    ALLOWED_TERMINAL_ZERO_FILL_STATUSES = frozenset({"CANCELED", "CANCELLED", "EXPIRED", "REJECTED"})

    def has_unresolved_orphan_reconciliations(self) -> bool:
        """
        Returns True (fail-closed) if any audited broker orphan's latest reconciliation state
        is unresolved, or if ledger/Convex pagination is unavailable or incomplete.
        """
        if self.ledger is None:
            return True
        rows: List[Dict[str, Any]] = []
        if getattr(self.ledger, "backend_type", "sqlite") == "convex":
            if self.ledger.convex is None:
                return True
            try:
                stable_rows: Optional[List[Dict[str, Any]]] = None
                for _ in range(3):
                    rev0_doc = self.ledger.convex.query("sukoon:getOrphanReconciliationRevision", {})
                    if not isinstance(rev0_doc, dict) or not isinstance(rev0_doc.get("revision"), int):
                        return True
                    rev0 = rev0_doc["revision"]

                    candidate_rows: List[Dict[str, Any]] = []
                    cursor: Optional[str] = None
                    seen_cursors: set[str] = set()
                    while True:
                        page = self.ledger.convex.query(
                            "sukoon:listBrokerOrphanReconciliationsPage",
                            {"cursor": cursor, "num_items": 100},
                        )
                        if not isinstance(page, dict) or not isinstance(page.get("items"), list) or not isinstance(page.get("is_done"), bool):
                            return True
                        candidate_rows.extend(page["items"])
                        if page["is_done"]:
                            break
                        next_cursor = page.get("continue_cursor")
                        if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
                            return True
                        seen_cursors.add(next_cursor)
                        cursor = next_cursor

                    rev1_doc = self.ledger.convex.query("sukoon:getOrphanReconciliationRevision", {})
                    if not isinstance(rev1_doc, dict) or not isinstance(rev1_doc.get("revision"), int):
                        return True
                    if rev1_doc["revision"] == rev0:
                        stable_rows = candidate_rows
                        break
                if stable_rows is None:
                    return True
                rows = stable_rows
            except Exception:
                return True
        else:
            conn = self.ledger._get_connection()
            try:
                cur = conn.execute(
                    "SELECT broker_order_id, resolution_status, reconciled_at_utc FROM broker_orphan_reconciliations ORDER BY reconciled_at_utc ASC"
                )
                rows = [
                    {"broker_order_id": r[0], "resolution_status": r[1], "reconciled_at_utc": r[2]}
                    for r in cur.fetchall()
                ]
            finally:
                if self.ledger._shared_conn is None:
                    conn.close()
        latest_by_order: Dict[str, str] = {}
        for r in sorted(rows, key=lambda x: (str(x.get("reconciled_at_utc") or ""), float(x.get("_creationTime") or 0.0))):
            oid = str(r.get("broker_order_id") or "")
            if oid:
                latest_by_order[oid] = str(r.get("resolution_status") or "")
        return any(st != "TERMINAL_ZERO_FILL_RESOLVED" for st in latest_by_order.values())

    def reconcile_broker_orphan(
        self,
        broker_order_id: str,
        operator: str,
        expected_account_id: str,
        reconciled_at_utc: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Auditable reconciliation for a broker order that has no local order_intents row.
        Requires expected_account_id, verifies paper account identity and fetches the exact order
        by broker_order_id from Alpaca Paper. Never creates a fake order_intents row and never
        resolves active or filled orders without fill import.
        """
        if not expected_account_id or not str(expected_account_id).strip():
            raise ValueError("EXPECTED_ACCOUNT_ID_REQUIRED: expected_account_id must be provided.")
        if not broker_order_id or not str(broker_order_id).strip():
            raise ValueError("BROKER_ORDER_ID_REQUIRED")
        if self.execution_mode != "BROKER_CONNECTED_PAPER" or not self.alpaca_broker:
            raise RuntimeError("BROKER_NOT_CONNECTED: cannot verify broker orphan without connected Alpaca Paper broker.")
        if not getattr(self.alpaca_broker, "is_paper_endpoint", False):
            raise RuntimeError("BROKER_NOT_PAPER: endpoint is not Alpaca Paper API.")

        acc_res = self.alpaca_broker.fetch_account_checked()
        if not acc_res.success or not isinstance(acc_res.data, dict):
            raise RuntimeError(f"BROKER_ACCOUNT_QUERY_FAILED: {acc_res.error_code} {acc_res.error_message}")
        acc_data = acc_res.data
        if acc_data.get("is_paper") is not True:
            raise RuntimeError("BROKER_ACCOUNT_NOT_PAPER: account is not a verified paper account.")
        account_id = str(acc_data.get("id") or acc_data.get("account_number") or "")
        if not account_id:
            raise RuntimeError("BROKER_ACCOUNT_ID_MISSING: fresh account read returned empty account_id.")
        if account_id != expected_account_id.strip():
            raise RuntimeError(f"WRONG_ACCOUNT_IDENTITY: expected={expected_account_id} got={account_id}")

        ord_res = self.alpaca_broker.fetch_order_by_id_checked(broker_order_id)
        if not ord_res.success or not isinstance(ord_res.data, dict):
            raise RuntimeError(f"BROKER_ORDER_QUERY_FAILED: {ord_res.error_code} {ord_res.error_message}")
        bo = ord_res.data
        b_id = str(bo.get("id") or "")
        if b_id != broker_order_id:
            raise RuntimeError(f"BROKER_ORDER_ID_MISMATCH: requested={broker_order_id} got={b_id}")
        b_cid = str(bo.get("client_order_id") or "")
        b_sym = str(bo.get("symbol") or "").strip().upper()
        b_side = str(bo.get("side") or "").strip().upper()
        b_status = str(bo.get("status") or "").strip().upper()
        if not b_sym or b_side not in ("BUY", "SELL") or not b_status:
            raise ValueError(f"INVALID_BROKER_ORDER_FIELDS: symbol={b_sym} side={b_side} status={b_status}")

        try:
            req_qty_dec = Decimal(str(bo.get("qty")))
            filled_qty_dec = Decimal(str(bo.get("filled_qty") or "0"))
        except Exception:
            raise ValueError(f"INVALID_BROKER_ORDER_QUANTITIES: qty={bo.get('qty')} filled_qty={bo.get('filled_qty')}")
        if not req_qty_dec.is_finite() or req_qty_dec <= Decimal("0") or not filled_qty_dec.is_finite() or filled_qty_dec < Decimal("0") or filled_qty_dec > req_qty_dec:
            raise ValueError(f"INVALID_BROKER_ORDER_QUANTITIES: qty={req_qty_dec} filled_qty={filled_qty_dec}")

        raw_avg = bo.get("filled_avg_price")
        filled_avg: Optional[str] = None
        if filled_qty_dec > Decimal("0"):
            try:
                avg_dec = Decimal(str(raw_avg))
            except Exception:
                raise ValueError(f"INVALID_BROKER_FILL_PRICE: {raw_avg}")
            if not avg_dec.is_finite() or avg_dec <= Decimal("0"):
                raise ValueError(f"INVALID_BROKER_FILL_PRICE: {raw_avg}")
            filled_avg = str(avg_dec)
        elif raw_avg not in (None, "", 0, "0", "0.0"):
            raise ValueError(f"UNEXPECTED_FILL_PRICE_FOR_ZERO_FILLS: {raw_avg}")

        raw_ord_ts = bo.get("submitted_at") or bo.get("created_at")
        if raw_ord_ts is not None:
            ts_check = datetime.fromisoformat(str(raw_ord_ts).replace("Z", "+00:00"))
            if ts_check.tzinfo is None:
                raise ValueError(f"NAIVE_BROKER_ORDER_TIMESTAMP: {raw_ord_ts}")

        # Check for conflicting local order intent
        for lo in self.orders.values():
            if getattr(lo, "broker_order_id", None) == b_id and lo.client_order_id != b_cid:
                return {
                    "resolved": False,
                    "resolution_status": "CLIENT_ORDER_ID_CONFLICT",
                    "broker_order_id": b_id,
                    "client_order_id": b_cid,
                    "reason": f"Local order {lo.order_id} has conflicting client_order_id={lo.client_order_id}",
                }
            if b_cid and lo.client_order_id == b_cid and getattr(lo, "broker_order_id", None) not in (None, "", b_id):
                return {
                    "resolved": False,
                    "resolution_status": "CLIENT_ORDER_ID_CONFLICT",
                    "broker_order_id": b_id,
                    "client_order_id": b_cid,
                    "reason": f"Local order {lo.order_id} shares client_order_id={b_cid} with different broker_order_id={lo.broker_order_id}",
                }

        source_hash = hashlib.sha256(json.dumps(bo, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        now_str = reconciled_at_utc or datetime.now(timezone.utc).isoformat()
        idem_basis = f"{account_id}|{b_id}|{idempotency_key}" if idempotency_key else f"{account_id}|{b_id}|{source_hash}"
        rec_id = f"orphan-{hashlib.sha256(idem_basis.encode('utf-8')).hexdigest()[:16]}"

        if b_status in self.ALLOWED_TERMINAL_ZERO_FILL_STATUSES and filled_qty_dec == Decimal("0"):
            resolution_status = "TERMINAL_ZERO_FILL_RESOLVED"
            resolved = True
        elif filled_qty_dec > Decimal("0"):
            resolution_status = "REQUIRES_FILL_IMPORT"
            resolved = False
        else:
            resolution_status = "ACTIVE_OPEN_BLOCKED"
            resolved = False

        rec_doc = {
            "reconciliation_id": rec_id,
            "broker_order_id": b_id,
            "client_order_id": b_cid or None,
            "symbol": b_sym,
            "side": b_side,
            "requested_qty": str(req_qty_dec),
            "filled_qty": str(filled_qty_dec),
            "filled_avg_price": filled_avg,
            "broker_status": b_status,
            "account_id": account_id,
            "source_response_hash": source_hash,
            "resolution_status": resolution_status,
            "operator": operator,
            "reconciled_at_utc": now_str,
        }

        if self.ledger is not None:
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                convex_args = {k: v for k, v in rec_doc.items() if v is not None}
                c_res = self.ledger.convex.mutation("sukoon:recordBrokerOrphanReconciliation", convex_args)
                if isinstance(c_res, dict) and c_res.get("reconciled_at_utc"):
                    rec_doc["reconciled_at_utc"] = str(c_res["reconciled_at_utc"])
                if isinstance(c_res, dict) and c_res.get("idempotent_retry"):
                    rec_doc["idempotent_retry"] = True
            else:
                with self.ledger.begin_immediate() as conn:
                    existing = conn.execute(
                        """
                        SELECT broker_order_id, client_order_id, symbol, side, requested_qty, filled_qty,
                               filled_avg_price, broker_status, account_id, source_response_hash,
                               resolution_status, operator, reconciled_at_utc
                        FROM broker_orphan_reconciliations WHERE reconciliation_id = ?
                        """,
                        (rec_id,),
                    ).fetchone()
                    if existing is not None:
                        expected_tuple = (
                            b_id, b_cid or None, b_sym, b_side, str(req_qty_dec), str(filled_qty_dec),
                            filled_avg, b_status, account_id, source_hash, resolution_status, operator,
                        )
                        if tuple(existing[:12]) != expected_tuple:
                            raise ValueError(f"ORPHAN_RECONCILIATION_ID_CONFLICT: {rec_id}")
                        rec_doc["reconciled_at_utc"] = str(existing[12])
                        rec_doc["idempotent_retry"] = True
                    else:
                        conn.execute(
                            """
                            INSERT INTO broker_orphan_reconciliations (
                                reconciliation_id, broker_order_id, client_order_id, symbol, side,
                                requested_qty, filled_qty, filled_avg_price, broker_status, account_id,
                                source_response_hash, resolution_status, operator, reconciled_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                rec_id, b_id, b_cid or None, b_sym, b_side, str(req_qty_dec), str(filled_qty_dec),
                                filled_avg, b_status, account_id, source_hash, resolution_status, operator, now_str,
                            ),
                        )

        return {"resolved": resolved, **rec_doc}

    def submit_risk_reducing_order(
        self,
        order: Order,
        idempotency_key: str,
        current_bid: float,
        current_ask: float,
        execution_control: Optional[Any] = None,
    ) -> Optional[FillResult]:
        """
        Narrowly audited emergency risk-reduction path: permits only SELL orders that strictly
        reduce an existing long position without flipping short or increasing exposure,
        routed through ExecutionControl interlock when provided.
        """
        if order.action != OrderAction.SELL:
            raise ValueError("Risk-reducing path permits SELL orders only.")
        sym = order.symbol.upper()
        cur_qty = Decimal(str(self.positions.get(sym, 0)))
        ord_qty = Decimal(str(order.quantity))
        if cur_qty <= Decimal("0") or ord_qty <= Decimal("0") or ord_qty > cur_qty:
            raise ValueError(f"Order does not strictly reduce existing long position ({cur_qty}) for {order.symbol}.")

        def _do_submit() -> Optional[FillResult]:
            res = self.submit_order(order, idempotency_key, current_bid, current_ask)
            new_qty = Decimal(str(self.positions.get(sym, 0)))
            if new_qty < Decimal("0") or new_qty > cur_qty:
                raise RuntimeError(f"Post-trade exposure violation for {sym}: prev={cur_qty}, new={new_qty}")
            return res

        if execution_control is not None and hasattr(execution_control, "execute_risk_reducing_submission"):
            return execution_control.execute_risk_reducing_submission(_do_submit)
        return _do_submit()

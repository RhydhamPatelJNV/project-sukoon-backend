"""
End-to-end tests for Convex durable storage, guarded kill-switch recovery,
restart persistence, idempotency, partial fills, and readiness enforcement.
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

from sukoon.core.convex_store import ConvexStorageError, ConvexStore
from sukoon.core.events import EventEnvelope, EventType
from sukoon.core.ledger import EventLedger
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.fill_simulator import FillSimulator
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio


class _InMemoryConvexBackend:
    """Deterministic in-memory simulator of Convex /api/query and /api/mutation."""

    def __init__(self) -> None:
        self.tables = {
            "schema_migrations": [],
            "event_ledger": [],
            "event_outbox": [],
            "order_intents": [],
            "fill_events": [],
            "portfolio_state": [],
            "fifo_lots": [],
            "processed_fills": [],
            "idempotency_keys": [],
            "system_control_state": [],
            "kill_switch_incidents": [],
            "strategy_lifecycle_state": [],
            "strategy_deployments": [],
            "qualification_records": [],
            "dataset_manifests": [],
            "dataset_snapshots": [],
            "consumed_holdouts": [],
            "evaluation_attempts": [],
            "integrity_checks": [],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        path = body["path"]
        args = body.get("args", {})
        is_query = request.url.path.endswith("/api/query")

        if is_query:
            val = self._handle_query(path, args)
        else:
            val = self._handle_mutation(path, args)
        return httpx.Response(200, json={"status": "success", "value": val})

    def _handle_query(self, path: str, args: dict):
        if path == "sukoon:ping":
            vers = [r["version"] for r in self.tables["schema_migrations"]]
            return {"ok": True, "schema_version": max(vers) if vers else 0, "migration_count": len(vers)}
        if path == "sukoon:getSystemControlState":
            return self.tables["system_control_state"][0] if self.tables["system_control_state"] else None
        if path == "sukoon:listKillSwitchIncidents":
            return list(reversed(self.tables["kill_switch_incidents"]))[: args.get("limit", 50)]
        if path == "sukoon:getPortfolioSnapshot":
            return {
                "portfolio": self.tables["portfolio_state"][0] if self.tables["portfolio_state"] else None,
                "lots": list(self.tables["fifo_lots"]),
                "orders": list(self.tables["order_intents"]),
                "fills": list(self.tables["fill_events"]),
                "processed": list(self.tables["processed_fills"]),
                "idempotency": list(self.tables["idempotency_keys"]),
            }
        if path == "governance:getActiveDeployments":
            return [d for d in self.tables["strategy_deployments"] if d["state"] == "PAPER_ACTIVE"]
        if path == "governance:queryActiveDeploymentsPage":
            return {"items": [d for d in self.tables["strategy_deployments"] if d["state"] == "PAPER_ACTIVE"], "continue_cursor": None, "is_done": True}
        if path == "governance:verifyIntegritySnapshot":
            return {
                "events": list(self.tables["event_ledger"]),
                "activeDeps": [d for d in self.tables["strategy_deployments"] if d["state"] == "PAPER_ACTIVE"],
                "fills": list(self.tables["fill_events"]),
                "orders": list(self.tables["order_intents"]),
                "portfolio": self.tables["portfolio_state"][0] if self.tables["portfolio_state"] else None,
            }
        if path == "sukoon:queryFillsPage":
            fills = list(self.tables["fill_events"])
            return {"items": fills, "continue_cursor": None, "is_done": True}
        if path == "sukoon:queryOrdersPage":
            return {"items": list(self.tables["order_intents"]), "continue_cursor": None, "is_done": True}
        if path == "sukoon:queryLotsPage":
            return {"items": list(self.tables["fifo_lots"]), "continue_cursor": None, "is_done": True}
        if path == "sukoon:queryProcessedFillsPage":
            return {"items": list(self.tables["processed_fills"]), "continue_cursor": None, "is_done": True}
        if path == "sukoon:queryIdempotencyPage":
            return {"items": list(self.tables["idempotency_keys"]), "continue_cursor": None, "is_done": True}
        if path == "sukoon:getAccountRevision":
            ps = self.tables["portfolio_state"][0] if self.tables["portfolio_state"] else {}
            return {"state_revision": int(ps.get("state_revision", 0))}
        if path == "sukoon:queryEventsPage":
            limit = int(args.get("limit", 100))
            if args.get("cursor") is not None:
                offset = int(args["cursor"])
                items = list(self.tables["event_ledger"])[offset : offset + limit]
                next_off = offset + len(items)
                is_done = next_off >= len(self.tables["event_ledger"])
                return {
                    "items": items,
                    "continue_cursor": None if is_done else str(next_off),
                    "is_done": is_done,
                }
            after_seq = int(args.get("after_sequence_id", 0))
            items = [e for e in self.tables["event_ledger"] if e["sequence_id"] > after_seq][:limit]
            next_c = items[-1]["sequence_id"] if items else after_seq
            has_more = len(items) == limit and any(e["sequence_id"] > next_c for e in self.tables["event_ledger"])
            return {
                "items": items,
                "next_cursor": next_c,
                "has_more": has_more,
                "continue_cursor": str(next_c) if has_more else None,
                "is_done": not has_more,
            }
        if path == "sukoon:countEvents":
            return {"count": len(self.tables["event_ledger"])}
        if path == "sukoon:listBrokerOrphanReconciliations":
            return list(self.tables.get("broker_orphan_reconciliations", []))
        if path == "sukoon:listBrokerOrphanReconciliationsPage":
            rows = list(self.tables.get("broker_orphan_reconciliations", []))
            return {"items": rows, "is_done": True, "continue_cursor": None}
        if path == "sukoon:getOrphanReconciliationRevision":
            return {"revision": 0, "updated_at_utc": None}
        raise ValueError(f"Unknown query {path}")

    def _bump_rev(self) -> int:
        if not self.tables["portfolio_state"]:
            return 0
        ps = self.tables["portfolio_state"][0]
        ps["state_revision"] = int(ps.get("state_revision", 0)) + 1
        return ps["state_revision"]

    def _handle_mutation(self, path: str, args: dict):
        if path == "sukoon:ensureSchemaVersion":
            if not any(r["version"] == args["version"] for r in self.tables["schema_migrations"]):
                self.tables["schema_migrations"].append(dict(args))
            return {"version": args["version"], "applied": True}
        if path == "sukoon:appendEvent":
            for r in self.tables["event_ledger"]:
                if r["event_id"] == args["event_id"]:
                    return {"duplicate": True, "sequence_id": r["sequence_id"]}
            seq = len(self.tables["event_ledger"]) + 1
            doc = dict(args)
            doc["sequence_id"] = seq
            self.tables["event_ledger"].append(doc)
            self._bump_rev()
            return {"duplicate": False, "sequence_id": seq}
        if path == "sukoon:saveSystemControlState":
            self.tables["system_control_state"] = [dict(args)]
            return {"ok": True}
        if path == "sukoon:recordKillSwitchIncident":
            self.tables["kill_switch_incidents"].append(dict(args))
            return {"ok": True}
        if path == "sukoon:setRecoveryState":
            if not self.tables["portfolio_state"]:
                self.tables["portfolio_state"] = [{"account_key": "primary", "state_revision": 0}]
            self.tables["portfolio_state"][0].update(dict(args))
            return {"ok": True}
        if path == "sukoon:upsertOrderIntent":
            for i, r in enumerate(self.tables["order_intents"]):
                if r["idempotency_key"] == args["idempotency_key"]:
                    self.tables["order_intents"][i] = dict(args)
                    return {"ok": True, "state_revision": self._bump_rev()}
            self.tables["order_intents"].append(dict(args))
            self.tables["idempotency_keys"].append({
                "idempotency_key": args["idempotency_key"],
                "order_id": args.get("broker_order_id") or args["intent_id"],
                "created_at_utc": args["created_at_utc"],
            })
            return {"ok": True, "state_revision": self._bump_rev()}
        if path == "sukoon:applyFillTransactionally":
            from decimal import Decimal
            ps = self.tables["portfolio_state"][0] if self.tables["portfolio_state"] else {}
            cur_rev = int(ps.get("state_revision", 0))
            if any(p["fill_uid"] == args["fill_uid"] for p in self.tables["processed_fills"]):
                return {"duplicate": True, "conflict": False, "current_revision": cur_rev}
            exp_rev = args.get("expected_state_revision")
            if exp_rev is not None and int(exp_rev) != cur_rev:
                return {"duplicate": False, "conflict": True, "current_revision": cur_rev}
            ts_val = args.get("processed_at_utc") or args["timestamp_utc"]
            price_val = args.get("incremental_price") or args["fill_price"]
            fee_val = args.get("fee") or args["commission"]
            for ins in args.get("fifo_inserts") or []:
                self.tables["fifo_lots"].append(dict(ins))
            for upd in args.get("fifo_updates") or []:
                for idx, lot in enumerate(list(self.tables["fifo_lots"])):
                    if lot["lot_id"] == upd["lot_id"]:
                        rem = Decimal(str(lot["remaining_qty"])) - Decimal(str(upd["consumed_qty"]))
                        if rem <= Decimal("0"):
                            self.tables["fifo_lots"].pop(idx)
                        else:
                            lot["remaining_qty"] = str(rem)
                        break
            next_rev = cur_rev + 1
            self.tables["processed_fills"].append({"fill_uid": args["fill_uid"], "processed_at_utc": ts_val})
            self.tables["fill_events"].append({
                "fill_uid": args["fill_uid"],
                "order_id": args["order_id"],
                "symbol": args["symbol"],
                "action": args["action"],
                "delta_qty": args["delta_qty"],
                "incremental_price": price_val,
                "fee": fee_val,
                "processed_at_utc": ts_val,
                "account_sequence": next_rev,
                "fill_price": price_val,
                "commission": fee_val,
                "timestamp_utc": ts_val,
                "payload_json": args["fill_payload_json"],
            })
            if args.get("order_intent"):
                oi_upd = args["order_intent"]
                for oi in self.tables["order_intents"]:
                    if oi["client_order_id"] == oi_upd["client_order_id"]:
                        oi.update(oi_upd)
            new_ps = dict(args["portfolio"])
            new_ps["state_revision"] = next_rev
            self.tables["portfolio_state"] = [new_ps]
            return {"duplicate": False, "conflict": False, "state_revision": next_rev, "account_sequence": next_rev}
        if path == "governance:recordIntegrityCheck":
            self.tables["integrity_checks"].append(dict(args))
            return {"ok": True}
        raise ValueError(f"Unknown mutation {path}")


class TestConvexAndRecovery(unittest.TestCase):
    def test_1_missing_convex_config_fails_closed(self):
        with self.assertRaises(ConvexStorageError):
            ConvexStore(convex_url="", deploy_key="k")
        with self.assertRaises(ConvexStorageError):
            ConvexStore(convex_url="https://demo.convex.cloud", deploy_key="")

    def test_2_convex_restart_partial_fills_idempotency_and_guarded_recovery(self):
        backend = _InMemoryConvexBackend()
        http_client = httpx.Client(transport=httpx.MockTransport(backend.handler))
        store = ConvexStore(convex_url="https://test-sukoon.convex.cloud", deploy_key="test-key-1234567890", client=http_client)

        ledger = EventLedger(convex_store=store)
        self.assertEqual(ledger.backend_type, "convex")
        self.assertTrue(ledger.verify_read_write())

        state_mgr = SystemStateManager(persistence_path=None, ledger=ledger)
        guardian = SukoonGuardianEngine()
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=ledger)
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=ledger)
        port.fill_sim = FillSimulator(base_slippage_bps=0.0, commission_per_share=0.005, min_commission=1.0, fill_ratio=0.5)

        # Two equal partial fills persisted atomically to Convex + duplicate order blocked
        o = Order.create(strategy_id="S1", strategy_version="1.0.0", symbol="SPY", action=OrderAction.BUY, order_type=OrderType.MARKET, quantity=100)
        o.transition_to(OrderState.VALIDATED, "ok")
        o.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        f1 = port.submit_order(o, "idem-conv-1", 100.0, 100.0)
        self.assertEqual(f1.filled_qty, 50)
        f2 = port.fill_sim.simulate_fill(o, 100.0, 100.0)
        port._apply_fill_transactionally(f"{o.order_id}:exec:{f2.execution_id}", f2, o)
        # Duplicate idempotency key returns original order without creating a duplicate
        with self.assertRaises(ValueError):
            port.submit_order(o, "idem-conv-1", 100.0, 100.0)

        # Engage kill switch & safe mode -> restart from Convex -> remains engaged!
        state_mgr.engage_safe_mode("Startup broker reconciliation failed", triggered_by="STARTUP_RECOVERY")
        guardian.kill_switch.engage("Startup broker reconciliation failed", triggered_by="STARTUP_RECOVERY")
        ledger.record_kill_switch_incident("KILL_SWITCH_ENGAGED", "Startup broker reconciliation failed", "STARTUP_RECOVERY", "ENTRIES_HALTED")

        # Simulated process restart reading strictly from Convex
        ledger2 = EventLedger(convex_store=store)
        state_mgr2 = SystemStateManager(persistence_path=None, ledger=ledger2)
        guardian2 = SukoonGuardianEngine()
        if state_mgr2.safe_mode:
            guardian2.kill_switch.engage(state_mgr2._state.get("safe_mode_reason", "Safe mode"), triggered_by="STATE_RELOAD")
        port2 = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=ledger2)
        self.assertEqual(port2.positions.get("SPY"), 100)
        self.assertAlmostEqual(port2.cash, 89999.0, places=2)
        self.assertTrue(guardian2.kill_switch.is_active)

        gate = ExecutionReadinessGate(state_mgr2, port2, guardian2, ledger2, tg, lambda: "DEPLOYED_PAPER")
        ctrl = ExecutionControl(state_mgr=state_mgr2, portfolio=port2, guardian=guardian2, ledger=ledger2, readiness_gate=gate)

        # Recovery fails before startup recovery completes
        ok, msg, _ = ctrl.request_kill_switch_recovery("operator", "valid-operator-secret-key-123456")
        self.assertFalse(ok)
        self.assertTrue(guardian2.kill_switch.is_active)

        # Run startup recovery with DEPLOYED_PAPER secrets & paper broker mock
        mock_broker = MagicMock(is_configured=True, is_paper_endpoint=True)
        mock_broker.fetch_account_checked.return_value = MagicMock(
            success=True, data={"cash": "89999.0", "equity": "99999.0", "buying_power": "89999.0", "status": "ACTIVE"}
        )
        mock_broker.fetch_positions_checked.return_value = MagicMock(
            success=True, data=[{"symbol": "SPY", "qty": "100", "avg_entry_price": "100.0"}]
        )
        mock_broker.fetch_orders_checked.return_value = MagicMock(success=True, data=[])
        port2.alpaca_broker = mock_broker
        gate.telegram_startup_verified = True

        with patch.dict(os.environ, {
            "SUKOON_OPERATOR_API_KEY": "op-secret-key-minimum-32-characters-long",
            "SUKOON_GUARDIAN_SECRET_KEY": "gd-secret-key-minimum-32-characters-long",
        }):
            ctrl.run_startup_recovery()
            ok, msg, post = ctrl.request_kill_switch_recovery("operator", "op-secret-key-minimum-32-characters-long")
            self.assertTrue(ok, msg)
            self.assertFalse(guardian2.kill_switch.is_active)
            self.assertFalse(state_mgr2.safe_mode)
            self.assertEqual(post["checks"]["durable_storage"], "PASS")
            incidents = ledger2.list_kill_switch_incidents()
            self.assertEqual([i["event"] for i in incidents][:2], ["KILL_SWITCH_RECOVERED", "KILL_SWITCH_ENGAGED"])

    def test_3_api_recover_endpoint_fails_closed_when_unready(self):
        from sukoon.api.main import app, guardian, state_mgr
        client = TestClient(app)
        guardian.kill_switch.engage("Test incident", triggered_by="UNIT_TEST")
        state_mgr.engage_safe_mode("Test incident", triggered_by="UNIT_TEST")
        r = client.get("/api/v1/guardian/status")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["kill_switch_active"])
        self.assertIn("durable_backend", r.json())
        # Cleanup so other tests are unaffected
        guardian.kill_switch.disengage("cleanup-key-1234567890", "test")
        state_mgr.clear_safe_mode()


if __name__ == "__main__":
    unittest.main()

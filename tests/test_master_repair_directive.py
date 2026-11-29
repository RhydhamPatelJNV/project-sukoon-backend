import os
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock
from starlette.testclient import TestClient

from sukoon.api.main import app, state_mgr
from sukoon.data.market_data import aggregate_bars
from sukoon.evolution.strategy_manager import StrategyEvolutionManager, StrategyLifecycle
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.saig import SAIGEngine


class TestBrokerExecutionIntegrity(unittest.TestCase):
    def _make_approved_order(self):
        o = Order.create(
            strategy_id="strat_1",
            strategy_version="1.0.0",
            symbol="SPY",
            action=OrderAction.BUY,
            quantity=10,
            order_type=OrderType.LIMIT,
            limit_price=500.0,
            environment="PAPER",
        )
        o.transition_to(OrderState.VALIDATED, "ok")
        o.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        return o

    def test_broker_rejection_never_creates_simulated_fill(self):
        broker = MagicMock()
        broker.is_configured = True
        broker.get_account.return_value = {"cash": "100000.0"}
        broker.get_positions.return_value = []
        broker.submit_order.side_effect = RuntimeError("Alpaca API rejected order (422): insufficient buying power")
        broker.get_order_by_client_id.return_value = None

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, alpaca_broker=broker, offline_mode=False)
        # Re-attach mock broker after __init__ (since persistence_path=None sets alpaca_broker=None in test mode)
        port.alpaca_broker = broker
        self.assertEqual(port.execution_mode, "BROKER_CONNECTED_PAPER")

        order = self._make_approved_order()
        with self.assertRaises(RuntimeError):
            port.submit_order(order, "idem-rej-1", 499.9, 500.0)

        self.assertEqual(order.current_state, OrderState.REJECTED)
        self.assertEqual(port.cash, 100000.0)
        self.assertEqual(port.positions, {})

    def test_broker_timeout_transitions_to_unknown_and_no_synthetic_fill(self):
        broker = MagicMock()
        broker.is_configured = True
        broker.submit_order.side_effect = RuntimeError("Alpaca submission timeout")
        broker.get_order_by_client_id.return_value = None

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True)
        port.alpaca_broker = broker

        order = self._make_approved_order()
        with self.assertRaises(RuntimeError):
            port.submit_order(order, "idem-to-1", 499.9, 500.0)

        self.assertEqual(order.current_state, OrderState.UNKNOWN_REQUIRES_RECONCILIATION)
        self.assertEqual(port.cash, 100000.0)

    def test_partial_fill_updates_only_filled_qty(self):
        broker = MagicMock()
        broker.is_configured = True
        broker.submit_order.return_value = {
            "id": "alp-ord-123",
            "status": "partially_filled",
            "filled_qty": "4",
            "filled_avg_price": "500.00",
        }

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True)
        port.alpaca_broker = broker

        order = self._make_approved_order()
        fill = port.submit_order(order, "idem-pf-1", 499.9, 500.0)
        self.assertIsNotNone(fill)
        self.assertEqual(fill.filled_qty, 4)
        self.assertEqual(port.positions.get("SPY"), 4)
        self.assertEqual(port.cash, 98000.0)


class TestDeployedPaperAuth(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self._orig_deploy = os.environ.get("SUKOON_DEPLOY_ENV")
        self._orig_op = os.environ.get("SUKOON_OPERATOR_API_KEY")
        self._orig_sec = os.environ.get("SUKOON_API_KEY_SECRET")
        self._orig_guard = os.environ.get("SUKOON_GUARDIAN_SECRET_KEY")

    def tearDown(self):
        for k, v in (
            ("SUKOON_DEPLOY_ENV", self._orig_deploy),
            ("SUKOON_OPERATOR_API_KEY", self._orig_op),
            ("SUKOON_API_KEY_SECRET", self._orig_sec),
            ("SUKOON_GUARDIAN_SECRET_KEY", self._orig_guard),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_deployed_paper_requires_strong_auth_and_separates_guardian_key(self):
        os.environ["SUKOON_DEPLOY_ENV"] = "DEPLOYED_PAPER"
        os.environ.pop("SUKOON_OPERATOR_API_KEY", None)
        os.environ.pop("SUKOON_API_KEY_SECRET", None)

        # Missing operator auth in DEPLOYED_PAPER -> readiness False and 503 on protected routes
        r_ready = self.client.get("/api/v1/system/readiness")
        self.assertEqual(r_ready.status_code, 200)
        self.assertFalse(r_ready.json()["ready"])

        r_port = self.client.get("/api/v1/portfolio/paper")
        self.assertEqual(r_port.status_code, 503)

        # Configure distinct operator key and guardian key
        os.environ["SUKOON_OPERATOR_API_KEY"] = "operator-secret-key-min-32-bytes!!"
        os.environ["SUKOON_GUARDIAN_SECRET_KEY"] = "guardian-signing-key-min-32-bytes!"

        # Anonymous -> 401
        self.assertEqual(self.client.get("/api/v1/portfolio/paper").status_code, 401)
        # Guardian key used as operator auth -> 403
        self.assertEqual(
            self.client.get(
                "/api/v1/portfolio/paper",
                headers={"X-Sukoon-Operator-Key": "guardian-signing-key-min-32-bytes!"},
            ).status_code,
            403,
        )
        # Valid operator key -> 200
        self.assertEqual(
            self.client.get(
                "/api/v1/portfolio/paper",
                headers={"X-Sukoon-Operator-Key": "operator-secret-key-min-32-bytes!!"},
            ).status_code,
            200,
        )


class TestFreshReconciliation(unittest.TestCase):
    def test_stale_reconciliation_triggers_fresh_broker_query(self):
        from sukoon.orders.alpaca_broker import BrokerQueryResult
        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.fetch_account_checked.return_value = BrokerQueryResult(success=True, data={"cash": "100000.0"})
        broker.fetch_positions_checked.return_value = BrokerQueryResult(success=True, data=[])
        broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True)
        port.alpaca_broker = broker

        # Force stale reconciliation timestamp
        port._last_reconcile_epoch = 1.0
        metrics = port.get_risk_metrics(max_reconcile_age_seconds=5.0)
        self.assertTrue(metrics["is_reconciled"])
        self.assertEqual(broker.fetch_account_checked.call_count, 1)


class TestStrategyLifecycleAndPause(unittest.TestCase):
    def test_seed_not_confident_active_and_pause_is_non_runnable(self):
        mgr = StrategyEvolutionManager(persistence_path=None)
        seed = mgr.strategies["AUTO_EMA_TREND_MOMENTUM"]
        self.assertEqual(seed.lifecycle, StrategyLifecycle.INCUBATING)

        # PAUSE must transition to PAUSED (not PROBATION) and exclude from runnable
        mgr.set_user_action("AUTO_EMA_TREND_MOMENTUM", "PAUSE", operator="tester")
        self.assertEqual(seed.lifecycle, StrategyLifecycle.PAUSED)
        runnable_ids = [s.strategy_id for s in mgr.get_runnable_strategies()]
        self.assertNotIn("AUTO_EMA_TREND_MOMENTUM", runnable_ids)

        # Manual PROMOTE blocked by SAIG when empirical evidence is missing
        with self.assertRaises(ValueError):
            mgr.set_user_action("AUTO_EMA_TREND_MOMENTUM", "PROMOTE", operator="tester")


class TestQuantAndMarketData(unittest.TestCase):
    def test_negative_returns_produce_failed_sharpe_and_conditional_pass_blocks(self):
        saig = SAIGEngine()
        spec = {
            "strategy_id": "TEST_NEG",
            "hypothesis": "Test negative expectancy",
            "timeframe": "1Day",
            "parameters": {"fast_period": 9, "slow_period": 21, "take_profit_pct": 2.0, "stop_loss_pct": 1.0},
            "universe": ["SPY", "QQQ", "AAPL"],
        }
        neg_returns = [-0.01, -0.02, 0.005, -0.015, -0.01] * 4
        verdict = saig.evaluate_strategy_candidate(spec, neg_returns, neg_returns)
        self.assertFalse(verdict.passed)
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R08", roles)

    def test_session_aligned_aggregation_anchors_to_rth_open_and_separates_premarket(self):
        # 2026-11-20 is EST (UTC-5): 09:30 ET = 14:30 UTC
        bars = [
            # 09:00 ET (PRE_MARKET)
            {"open": 99.0, "high": 99.5, "low": 98.5, "close": 99.2, "volume": 100, "timestamp_utc": "2026-11-20T14:00:00+00:00"},
            # 09:30 ET & 10:30 ET (REGULAR_MARKET first 2Hour candle: 09:30-11:30 ET)
            {"open": 100.0, "high": 101.0, "low": 99.5, "close": 100.5, "volume": 1000, "timestamp_utc": "2026-11-20T14:30:00+00:00"},
            {"open": 100.5, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 1500, "timestamp_utc": "2026-11-20T15:30:00+00:00"},
        ]
        agg = aggregate_bars(bars, factor=2, target_tf="2Hour")
        self.assertEqual(len(agg), 1)
        self.assertEqual(agg[0]["session_type"], "REGULAR_MARKET")
        self.assertEqual(agg[0]["volume"], 2500)
        self.assertEqual(agg[0]["start_timestamp_utc"], "2026-11-20T14:30:00+00:00")


if __name__ == "__main__":
    unittest.main()

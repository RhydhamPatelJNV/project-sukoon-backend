import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from starlette.testclient import TestClient

from sukoon.api.main import app, execution_control, paper_portfolio, readiness_gate, state_mgr
from sukoon.core.clock import USMarketCalendar
from sukoon.core.ledger import EventLedger
from sukoon.data.market_data import aggregate_bars
from sukoon.evolution.strategy_manager import StrategyEvolutionManager
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.autonomous_trader import AutonomousTrader
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.alpaca_broker import AlpacaPaperBroker, BrokerQueryResult
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.backtest import BacktestEngine
from sukoon.research.validation import ValidationEngine


class TestScenarioAPauseInterlock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state_mgr = SystemStateManager(persistence_path=os.path.join(self.tmp, "state.json"))
        self.ledger = EventLedger(":memory:")
        self.guardian = SukoonGuardianEngine()
        self.tg = TelegramAlertDispatcher(mock_mode=True)
        self.portfolio = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True)
        self.gate = ExecutionReadinessGate(
            self.state_mgr, self.portfolio, self.guardian, self.ledger, self.tg, lambda: "LOCAL_DEVELOPMENT"
        )
        self.ctrl = ExecutionControl(self.state_mgr, self.portfolio, self.guardian, self.ledger, self.gate)

    def test_pause_persists_invalidates_generation_and_blocks_atomic_submit(self):
        gen_before = self.ctrl.generation
        self.ctrl.request_pause(actor="ops", reason="Manual halt")
        self.assertTrue(self.ctrl.is_paused())
        self.assertEqual(self.ctrl.generation, gen_before + 1)

        # Even a scan holding old generation is blocked
        ok, msg = self.ctrl.can_submit_order(expected_generation=gen_before)
        self.assertFalse(ok)
        with self.assertRaises(RuntimeError):
            self.ctrl.execute_atomic_submission(lambda: "should_not_run", expected_generation=gen_before)

    def test_resume_denied_when_unknown_order_exists(self):
        self.ctrl.request_pause(actor="ops", reason="Halt")
        o = Order.create("s1", "1.0", "SPY", OrderAction.BUY, 5, OrderType.LIMIT, 500.0, environment="PAPER")
        o.transition_to(OrderState.VALIDATED, "ok")
        o.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        o.transition_to(OrderState.SUBMITTED, "ok")
        o.transition_to(OrderState.UNKNOWN_REQUIRES_RECONCILIATION, "timeout")
        self.portfolio.orders[o.order_id] = o

        ok, msg = self.ctrl.request_resume(actor="ops")
        self.assertFalse(ok)
        self.assertIn("unknown", msg.lower())


class TestScenarioBBrokerQueryFailClosed(unittest.TestCase):
    def test_positions_timeout_fails_reconciliation_and_preserves_positions(self):
        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.fetch_account_checked.return_value = BrokerQueryResult(success=True, data={"cash": "95000.0"})
        broker.fetch_positions_checked.return_value = BrokerQueryResult(
            success=False, data=None, error_code="TIMEOUT", error_message="Read timed out"
        )
        broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])

        port = PaperPortfolio(initial_cash=95000.0, persistence_path=None, offline_mode=True)
        port.positions = {"SPY": 10}
        port.alpaca_broker = broker

        # sync_with_alpaca must NOT clear SPY position
        self.assertFalse(port.sync_with_alpaca())
        self.assertEqual(port.positions.get("SPY"), 10)

        # reconcile_with_broker must fail closed
        rec = port.reconcile_with_broker()
        self.assertFalse(rec.is_synchronized)
        self.assertEqual(rec.status, "FAILED")


class TestScenarioCPendingExposureAndDups(unittest.TestCase):
    def test_pending_order_counts_toward_exposure_and_blocks_duplicate(self):
        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.submit_order.return_value = {"id": "brk-1", "status": "accepted", "filled_qty": "0"}

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True)
        port.alpaca_broker = broker

        o1 = Order.create("s1", "1.0", "SPY", OrderAction.BUY, 15, OrderType.LIMIT, 500.0, environment="PAPER")
        o1.transition_to(OrderState.VALIDATED, "ok")
        o1.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        port.submit_order(o1, "idem-1", 499.9, 500.0)

        exp = port.get_pending_exposure("SPY")
        self.assertEqual(exp["pending_buy_qty"], 15)
        self.assertEqual(exp["pending_buy_notional"], 7500.0)

        # Duplicate pending order for same (s1, SPY, BUY) is blocked
        o2 = Order.create("s1", "1.0", "SPY", OrderAction.BUY, 5, OrderType.LIMIT, 500.0, environment="PAPER")
        o2.transition_to(OrderState.VALIDATED, "ok")
        o2.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        with self.assertRaises(ValueError):
            port.submit_order(o2, "idem-2", 499.9, 500.0)

        # Guardian evaluates projected concentration (15 pending + 10 new = 25 * 500 = $12,500 > 10% of $100k)
        guardian = SukoonGuardianEngine()
        o3 = Order.create("s2", "1.0", "SPY", OrderAction.BUY, 10, OrderType.LIMIT, 500.0, environment="PAPER")
        dec = guardian.evaluate_order(
            order=o3,
            current_cash=100000.0,
            portfolio_equity=100000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            pending_buy_qty=exp["pending_buy_qty"],
            pending_buy_notional=exp["pending_buy_notional"],
        )
        self.assertFalse(dec.approved)
        self.assertTrue(any("concentration" in r.lower() for r in dec.reasons))


class TestScenarioDAndECrashRecoveryAndFillDeltas(unittest.TestCase):
    def test_async_partial_fills_and_restart_recovery(self):
        tmp = tempfile.mkdtemp()
        port_path = os.path.join(tmp, "port.json")
        try:
            broker = MagicMock()
            broker.is_configured = True
            broker.is_paper_endpoint = True
            broker.submit_order.return_value = {"id": "brk-99", "status": "accepted", "filled_qty": "0"}
            broker.fetch_account_checked.return_value = BrokerQueryResult(success=True, data={"cash": "100000.0"})
            broker.fetch_positions_checked.return_value = BrokerQueryResult(success=True, data=[])
            broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])

            p1 = PaperPortfolio(initial_cash=100000.0, persistence_path=port_path, offline_mode=True)
            p1.alpaca_broker = broker

            o = Order.create("s1", "1.0", "AAPL", OrderAction.BUY, 10, OrderType.LIMIT, 200.0, environment="PAPER")
            o.transition_to(OrderState.VALIDATED, "ok")
            o.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
            p1.submit_order(o, "idem-crash-1", 199.9, 200.0)

            # Simulate restart: load p2 from disk and poll partial fill (4) then remaining fill (10)
            p2 = PaperPortfolio(initial_cash=100000.0, persistence_path=port_path, offline_mode=True)
            p2.alpaca_broker = broker
            self.assertIn("brk-99", p2.orders)

            broker.fetch_orders_checked.return_value = BrokerQueryResult(
                success=True,
                data=[{"id": "brk-99", "client_order_id": o.client_order_id, "status": "partially_filled", "filled_qty": "4", "filled_avg_price": "200.0"}],
            )
            fills1 = p2.poll_active_orders()
            self.assertEqual(len(fills1), 1)
            self.assertEqual(fills1[0].filled_qty, 4)
            self.assertEqual(p2.positions.get("AAPL"), 4)

            # Duplicate poll of same cumulative 4 -> zero new fills
            self.assertEqual(len(p2.poll_active_orders()), 0)

            # Remaining 6 fill later -> cumulative 10 -> delta = 6
            broker.fetch_orders_checked.return_value = BrokerQueryResult(
                success=True,
                data=[{"id": "brk-99", "client_order_id": o.client_order_id, "status": "filled", "filled_qty": "10", "filled_avg_price": "200.0"}],
            )
            fills2 = p2.poll_active_orders()
            self.assertEqual(len(fills2), 1)
            self.assertEqual(fills2[0].filled_qty, 6)
            self.assertEqual(p2.positions.get("AAPL"), 10)
            self.assertEqual(p2.cash, 98000.0)
        finally:
            if os.path.exists(port_path):
                os.remove(port_path)
            if os.path.exists(tmp):
                os.rmdir(tmp)


class TestScenarioFAndGSecretsAndRoutes(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self._orig_op = os.environ.get("SUKOON_OPERATOR_API_KEY")
        self._orig_guard = os.environ.get("SUKOON_GUARDIAN_SECRET_KEY")

    def tearDown(self):
        for k, v in (("SUKOON_OPERATOR_API_KEY", self._orig_op), ("SUKOON_GUARDIAN_SECRET_KEY", self._orig_guard)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_equal_guardian_and_operator_keys_rejected(self):
        os.environ["SUKOON_OPERATOR_API_KEY"] = "identical-secret-key-32-bytes-long!"
        os.environ["SUKOON_GUARDIAN_SECRET_KEY"] = "identical-secret-key-32-bytes-long!"
        with self.assertRaises(RuntimeError):
            SukoonGuardianEngine()

    def test_all_private_read_and_cortex_routes_protected(self):
        os.environ["SUKOON_OPERATOR_API_KEY"] = "valid-operator-key-32-bytes-long!!"
        os.environ["SUKOON_GUARDIAN_SECRET_KEY"] = "valid-guardian-key-32-bytes-long!!"

        private_gets = [
            "/api/v1/system/state",
            "/api/v1/agents",
            "/api/v1/guardian/status",
            "/api/v1/strategies",
            "/api/v1/evolution/strategies",
            "/api/v1/autonomous/status",
            "/api/v1/telegram/status",
            "/api/v1/telegram/alerts",
            "/api/v1/portfolio/paper",
            "/api/v1/orders/history",
            "/api/v1/events",
        ]
        for path in private_gets:
            self.assertEqual(self.client.get(path).status_code, 401, f"{path} allowed anonymous access")
            self.assertEqual(
                self.client.get(path, headers={"X-Sukoon-Operator-Key": "valid-operator-key-32-bytes-long!!"}).status_code,
                200,
                f"{path} failed with valid key",
            )

        self.assertEqual(self.client.post("/api/v1/cortex/chat", json={"prompt": "hi"}).status_code, 401)


class TestScenarioHToLQuantTelegramCalendarPagination(unittest.TestCase):
    def test_strategy_specific_backtesting_and_dsr(self):
        bars = [
            {"open": 100 + i * 0.5, "high": 102 + i * 0.5, "low": 99 + i * 0.5, "close": 101 + i * 0.5, "volume": 1000, "timestamp_utc": f"2026-10-{(i % 28) + 1:02d}T15:00:00+00:00"}
            for i in range(40)
        ]
        res_mom = BacktestEngine.run_historical_backtest(bars, factor_type="MOMENTUM")
        res_mr = BacktestEngine.run_historical_backtest(bars, factor_type="MEAN_REVERSION")
        self.assertEqual(res_mom["factor_type"], "MOMENTUM")
        self.assertEqual(res_mr["factor_type"], "MEAN_REVERSION")
        with self.assertRaises(ValueError):
            BacktestEngine.run_historical_backtest(bars, factor_type="UNKNOWN_FAMILY")

        # DSR reference: 20 trials reduces p-value compared to 1 trial
        d1 = ValidationEngine.calculate_deflated_sharpe(2.0, trials_count=1, sample_length=60)
        d20 = ValidationEngine.calculate_deflated_sharpe(2.0, trials_count=20, sample_length=60)
        self.assertGreater(d1.deflated_sharpe_p_value, d20.deflated_sharpe_p_value)

    def test_telegram_outbox_retry_and_dead_letter(self):
        tg = TelegramAlertDispatcher(bot_token="bad", chat_id="123", mock_mode=False, outbox_path=None)
        with patch.object(tg, "_send_http", return_value=(False, "timeout")):
            msg = tg.dispatch("P0_CRITICAL", "Alert", "Body")
            self.assertFalse(msg.telegram_dispatched)
            self.assertEqual(tg.outbox_summary()["pending_retry"], 1)

        # Force immediate retry and recover
        tg._outbox[0]["next_attempt_epoch"] = 0.0
        with patch.object(tg, "_send_http", return_value=(True, None)):
            res = tg.retry_pending(max_attempts=5)
            self.assertEqual(res["delivered"], 1)
            self.assertEqual(tg.outbox_summary()["pending_retry"], 0)

    def test_holiday_early_close_and_missing_constituent_completeness(self):
        # Thanksgiving 2026-11-26 -> HOLIDAY
        st_hol = USMarketCalendar.current_status(datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(st_hol["market_phase"], "HOLIDAY")
        self.assertFalse(st_hol["is_regular_market_open"])

        # Missing 10:00 ET bar in 2Hour bucket (09:30 + 10:30 present, 10:00 missing on 1Min/30Min) -> incomplete
        bars = [
            {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 100, "timestamp_utc": "2026-11-20T14:30:00+00:00"},
            {"open": 100.5, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 100, "timestamp_utc": "2026-11-20T15:30:00+00:00"},
        ]
        # 2Hour from 1Hour -> 2 constituent bars (14:30, 15:30) -> complete!
        self.assertEqual(len(aggregate_bars(bars, factor=2, target_tf="2Hour")), 1)
        # Duplicate 14:30 bar with missing 15:30 bar -> len==2 would fool naive count, but exact timestamp check rejects it!
        dup_bars = [bars[0], bars[0]]
        self.assertEqual(len(aggregate_bars(dup_bars, factor=2, target_tf="2Hour")), 0)

    def test_historical_pagination_detects_repeated_token_and_exhaustion(self):
        broker = AlpacaPaperBroker(api_key="PKTEST", secret_key="SKTEST")
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"bars": [{"o": 1, "h": 2, "l": 1, "c": 2, "v": 10, "t": "2026-11-20T15:00:00Z"}], "next_page_token": "loop_tok"}
        with patch("httpx.get", return_value=resp):
            res = broker.fetch_bars_checked("SPY", max_pages=5)
            self.assertFalse(res.success)
            self.assertFalse(res.data["complete"])
            self.assertEqual(res.error_code, "REPEATED_PAGE_TOKEN")


if __name__ == "__main__":
    unittest.main()

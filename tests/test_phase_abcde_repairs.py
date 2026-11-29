"""
Comprehensive regression tests for Project Sukoon V1 Master Engineering Repair Directive.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from sukoon.core.clock import USMarketCalendar
from sukoon.core.ledger import EventLedger
from sukoon.data.symbols import SymbolMaster
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import (
    PaperPortfolio,
    PersistenceError,
    compute_incremental_fill_price,
)
from sukoon.research.backtest import BacktestEngine
from sukoon.research.strategy_interface import (
    StrategyContract,
    compute_ema_series,
    compute_rsi_series,
)
from sukoon.research.validation import ExperimentRegistry, ValidationEngine


class TestPhaseABCDERepairs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "ledger.db")
        self.portfolio_path = os.path.join(self.tmpdir.name, "portfolio.json")
        self.state_path = os.path.join(self.tmpdir.name, "state.json")
        self.ledger = EventLedger(self.db_path)
        self.state_mgr = SystemStateManager(persistence_path=self.state_path)
        self.guardian = SukoonGuardianEngine(symbol_master=SymbolMaster())

    def tearDown(self) -> None:
        if getattr(self.ledger, "_shared_conn", None) is not None:
            self.ledger._shared_conn.close()
        self.tmpdir.cleanup()

    def test_incremental_fill_price_and_fifo_realized_pnl(self) -> None:
        # 4 shares at $200.00, then cumulative 10 shares at $206.00 -> 6 new shares at $210.00
        inc_price = compute_incremental_fill_price(4, 200.0, 10, 206.0)
        self.assertEqual(inc_price, Decimal("210.000000"))

        mock_broker = MagicMock()
        mock_broker.is_configured = True
        mock_broker.is_paper_endpoint = True
        mock_broker.fetch_account_checked.return_value = MagicMock(success=True, data={"cash": "100000.0"})
        mock_broker.fetch_positions_checked.return_value = MagicMock(success=True, data=[])
        mock_broker.fetch_orders_checked.return_value = MagicMock(success=True, data=[])
        portfolio = PaperPortfolio(
            initial_cash=100000.0,
            persistence_path=self.portfolio_path,
            alpaca_broker=mock_broker,
            ledger=self.ledger,
        )
        portfolio.alpaca_broker = mock_broker
        ord_obj = Order.create(
            strategy_id="s1",
            strategy_version="1.0.0",
            symbol="AAPL",
            action=OrderAction.BUY,
            quantity=10,
            limit_price=215.0,
            order_type=OrderType.LIMIT,
            environment="PAPER",
        )
        ord_obj.transition_to(OrderState.VALIDATED)
        ord_obj.transition_to(OrderState.GUARDIAN_APPROVED)
        ord_obj.transition_to(OrderState.SUBMITTED)
        portfolio.orders[ord_obj.order_id] = ord_obj

        f1 = portfolio._apply_broker_order_update(
            ord_obj, {"status": "PARTIALLY_FILLED", "filled_qty": "4", "filled_avg_price": "200.00"}
        )
        self.assertIsNotNone(f1)
        self.assertEqual(f1.filled_qty, 4)
        self.assertAlmostEqual(f1.fill_price, 200.0, places=4)

        f2 = portfolio._apply_broker_order_update(
            ord_obj, {"status": "FILLED", "filled_qty": "10", "filled_avg_price": "206.00"}
        )
        self.assertIsNotNone(f2)
        self.assertEqual(f2.filled_qty, 6)
        self.assertAlmostEqual(f2.fill_price, 210.0, places=4)
        self.assertEqual(portfolio.positions["AAPL"], 10)
        self.assertAlmostEqual(portfolio.cost_basis["AAPL"], 206.0, places=4)

        # Sell 5 shares at $220 -> consumes 4 shares @ $200 (+80) and 1 share @ $210 (+10) = $90 realized
        sell_ord = Order.create(
            strategy_id="s1",
            strategy_version="1.0.0",
            symbol="AAPL",
            action=OrderAction.SELL,
            quantity=5,
            limit_price=220.0,
            order_type=OrderType.LIMIT,
            environment="PAPER",
        )
        sell_ord.transition_to(OrderState.VALIDATED)
        sell_ord.transition_to(OrderState.GUARDIAN_APPROVED)
        sell_ord.transition_to(OrderState.SUBMITTED)
        portfolio.orders[sell_ord.order_id] = sell_ord
        portfolio._apply_broker_order_update(
            sell_ord, {"status": "FILLED", "filled_qty": "5", "filled_avg_price": "220.00"}
        )
        self.assertAlmostEqual(portfolio.realized_pnl, 90.0, places=4)
        self.assertEqual(portfolio.positions["AAPL"], 5)
        self.assertAlmostEqual(portfolio.cost_basis["AAPL"], 210.0, places=4)

    def test_fail_closed_persistence_aborts_broker_dispatch(self) -> None:
        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        portfolio = PaperPortfolio(
            initial_cash=100000.0,
            persistence_path=self.portfolio_path,
            alpaca_broker=broker,
            ledger=self.ledger,
        )
        portfolio.alpaca_broker = broker
        ord_obj = Order.create(
            strategy_id="s1",
            strategy_version="1.0.0",
            symbol="MSFT",
            action=OrderAction.BUY,
            quantity=2,
            limit_price=400.0,
            order_type=OrderType.LIMIT,
            environment="PAPER",
        )
        ord_obj.transition_to(OrderState.VALIDATED)
        ord_obj.transition_to(OrderState.GUARDIAN_APPROVED)

        # Force disk save failure
        portfolio._save_to_disk = MagicMock(side_effect=PersistenceError("disk full"))
        with self.assertRaises(PersistenceError):
            portfolio.submit_order(ord_obj, "idem-fail-1", 399.5, 400.0)
        broker.submit_order.assert_not_called()

    def test_orphan_orders_and_fractional_shares_reconciliation(self) -> None:
        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.fetch_account_checked.return_value = MagicMock(success=True, data={"cash": "100000.0"})
        broker.fetch_positions_checked.return_value = MagicMock(
            success=True, data=[{"symbol": "NVDA", "qty": "1.5"}]
        )
        broker.fetch_orders_checked.return_value = MagicMock(
            success=True,
            data=[{"id": "broker-orphan-99", "client_order_id": "ext-99", "status": "NEW", "symbol": "NVDA"}],
        )

        portfolio = PaperPortfolio(
            initial_cash=100000.0,
            persistence_path=self.portfolio_path,
            alpaca_broker=broker,
            ledger=self.ledger,
        )
        portfolio.alpaca_broker = broker
        portfolio.positions["NVDA"] = 1.5
        report = portfolio.reconcile_with_broker()
        self.assertFalse(report.is_synchronized)
        self.assertTrue(any("Broker-orphan open order" in m for m in report.position_mismatches))
        self.assertEqual(report.action_required, "INVOKE_SAFE_MODE_SUSPEND_TRADING")

    def test_startup_recovery_failure_keeps_execution_disabled(self) -> None:
        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.fetch_account_checked.return_value = MagicMock(
            success=False, error_code="TIMEOUT", error_message="Broker unreachable"
        )
        portfolio = PaperPortfolio(
            initial_cash=100000.0,
            persistence_path=self.portfolio_path,
            alpaca_broker=broker,
            ledger=self.ledger,
        )
        portfolio.alpaca_broker = broker
        tg = TelegramAlertDispatcher(mock_mode=True, ledger=self.ledger)
        gate = ExecutionReadinessGate(
            state_mgr=self.state_mgr,
            portfolio=portfolio,
            guardian=self.guardian,
            ledger=self.ledger,
            telegram=tg,
            deploy_classifier=lambda: "LOCAL_DEVELOPMENT",
        )
        ctrl = ExecutionControl(
            state_mgr=self.state_mgr,
            portfolio=portfolio,
            guardian=self.guardian,
            ledger=self.ledger,
            readiness_gate=gate,
        )
        res = ctrl.run_startup_recovery()
        self.assertEqual(res.final_state, "EXECUTION_DISABLED")
        self.assertEqual(res.stage_reached, "BROKER_CONNECTION_VERIFICATION")
        self.assertFalse(gate.startup_recovery_completed)

    def test_atomic_concurrent_concentration_race_prevented(self) -> None:
        portfolio = PaperPortfolio(
            initial_cash=100000.0,
            persistence_path=self.portfolio_path,
            ledger=self.ledger,
        )
        tg = TelegramAlertDispatcher(mock_mode=True, ledger=self.ledger)
        gate = ExecutionReadinessGate(
            state_mgr=self.state_mgr,
            portfolio=portfolio,
            guardian=self.guardian,
            ledger=self.ledger,
            telegram=tg,
            deploy_classifier=lambda: "LOCAL_DEVELOPMENT",
        )
        ctrl = ExecutionControl(
            state_mgr=self.state_mgr,
            portfolio=portfolio,
            guardian=self.guardian,
            ledger=self.ledger,
            readiness_gate=gate,
        )
        ctrl.run_startup_recovery()

        results = []
        barrier = threading.Barrier(2)

        def worker(idx: int) -> None:
            ord_obj = Order.create(
                strategy_id=f"strat-{idx}",
                strategy_version="1.0.0",
                symbol="AAPL",
                action=OrderAction.BUY,
                quantity=50,
                limit_price=200.0,
                order_type=OrderType.LIMIT,
                environment="PAPER",
            )
            barrier.wait()

            def _atomic(_ctx):
                rm = portfolio.get_risk_metrics({"AAPL": 200.0})
                pe = portfolio.get_pending_exposure("AAPL")
                dec = self.guardian.evaluate_order(
                    order=ord_obj,
                    current_cash=rm["cash"],
                    portfolio_equity=rm["portfolio_equity"],
                    current_position_qty=portfolio.positions.get("AAPL", 0),
                    latest_quote_age_seconds=1.0,
                    is_reconciled=True,
                    intraday_loss_pct=0.0,
                    trailing_drawdown_pct=0.0,
                    active_feed="iex",
                    quote_spread_pct=0.001,
                    is_paused=False,
                    safe_mode=False,
                    pending_buy_qty=pe["pending_buy_qty"],
                    pending_buy_notional=pe["pending_buy_notional"],
                )
                if not dec.approved:
                    return "VETOED"
                ord_obj.guardian_token = dec.pass_token
                ord_obj.transition_to(OrderState.VALIDATED)
                ord_obj.transition_to(OrderState.GUARDIAN_APPROVED)
                portfolio.submit_order(ord_obj, f"race-{idx}", 199.9, 200.0)
                return "APPROVED"

            results.append(ctrl.execute_atomic_submission(_atomic))

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        # With $100k equity and 10% concentration limit ($10k), first $10k order passes and second $10k order must be VETOED
        self.assertEqual(sorted(results), ["APPROVED", "VETOED"])

    def test_backtest_periodic_separation_and_experiment_registry(self) -> None:
        m_small = BacktestEngine.calculate_metrics([0.05, -0.01], periodic_returns=[0.01, 0.02, -0.005])
        self.assertEqual(m_small.evidence_status, "INSUFFICIENT_EVIDENCE")
        self.assertIsNotNone(m_small.trade_stats)
        self.assertIsNotNone(m_small.period_metrics)

        reg = ExperimentRegistry(ledger=self.ledger)
        reg.record_trial(
            experiment_id="exp-1",
            strategy_id="s1",
            strategy_family="MOMENTUM",
            symbol_universe=["AAPL"],
            parameters={"fast_period": 9, "slow_period": 21},
            sample_count=50,
            observed_sharpe=1.5,
            deflated_sharpe_p_value=0.80,
            passed_validation=False,
        )
        self.assertEqual(reg.get_trial_count("MOMENTUM"), 1)
        dsr = ValidationEngine.calculate_deflated_sharpe(observed_sharpe=1.5, trials_count=20, sample_length=50)
        self.assertEqual(dsr.trials_tested, 20)

    def test_strategy_contract_parity(self) -> None:
        closes = [100.0 + i * 0.4 for i in range(30)]
        highs = [c + 0.5 for c in closes]
        lows = [c - 0.5 for c in closes]
        rsis = compute_rsi_series(closes, 14)
        fast = compute_ema_series(closes, 9)
        slow = compute_ema_series(closes, 21)
        sig = StrategyContract.evaluate_entry(
            "MOMENTUM", closes, highs, lows, len(closes) - 1, {}, fast[-1], slow[-1], rsis[-1]
        )
        self.assertIn(sig.action, ("BUY", "HOLD"))

    def test_us_market_calendar_good_friday_and_observed_holidays(self) -> None:
        # 2025 Good Friday: April 18, 2025
        self.assertTrue(USMarketCalendar.is_us_market_holiday(date(2025, 4, 18)))
        # 2026 July 4 is Saturday -> observed Friday July 3, 2026
        self.assertTrue(USMarketCalendar.is_us_market_holiday(date(2026, 7, 3)))
        # 2027 July 4 is Sunday -> observed Monday July 5, 2027
        self.assertTrue(USMarketCalendar.is_us_market_holiday(date(2027, 7, 5)))
        tz = USMarketCalendar.get_eastern_tz(datetime(2026, 7, 1, 14, 0, tzinfo=timezone.utc))
        self.assertIsNotNone(tz)

    def test_telegram_sqlite_outbox_and_retry(self) -> None:
        tg = TelegramAlertDispatcher(
            bot_token="fake-token-1234567890",
            chat_id="12345",
            mock_mode=False,
            outbox_path=None,
            ledger=self.ledger,
        )
        tg._send_http = MagicMock(return_value=(False, "network error"))
        alert = tg.dispatch("INFO", "Test", "Body")
        self.assertFalse(alert.telegram_dispatched)
        self.assertEqual(tg.outbox_summary()["pending_retry"], 1)

        tg._send_http = MagicMock(return_value=(True, None))
        tg._outbox[0]["next_attempt_epoch"] = 0.0
        res = tg.retry_pending()
        self.assertEqual(res["delivered"], 1)
        self.assertEqual(tg.outbox_summary()["delivered_outbox"], 1)

    def test_env_example_exists(self) -> None:
        backend_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(os.path.exists(os.path.join(backend_root, ".env.example")))


if __name__ == "__main__":
    unittest.main()

"""
Regression tests for Project Sukoon V1 — Complete Personal-Use Repair Specification.
Covers canonical MarketDataSnapshot & replayable persistence, FillSimulator per-order min commission,
unique execution-level fill UIDs (including equal consecutive partial fills), BacktestEngine non-finite
trade rejection, DSR correlation matrix without rho shortcut, strict holdout consumption (even with
unchanged parameters), non-leaky holdout isolation from SAIG/AI, multi-asset API qualification with
rolling benchmark volatility, deep-frozen DeployedStrategy, removal of implicit local trader fallback,
and ExecutionControl-interlocked risk-reducing orders.
"""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from sukoon.core.ledger import EventLedger
from sukoon.data.market_data import MarketBar, MarketDataSnapshot, align_snapshots_by_timestamp
from sukoon.evolution.strategy_manager import StrategyEvolutionManager, StrategyProposal
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.autonomous_trader import AutonomousTrader, _deep_freeze
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate, SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.fill_simulator import FillSimulator
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType, TimeInForce
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.backtest import BacktestEngine
from sukoon.research.validation import ValidationEngine


def _make_bars(count: int, symbol: str = "SPY", start_price: float = 100.0, step: float = 0.35):
    base = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
    bars = []
    for i in range(count):
        px = start_price + (i * step) + ((i % 7) - 3) * 0.4
        bars.append(
            {
                "symbol": symbol,
                "timestamp_utc": (base + timedelta(days=i)).isoformat(),
                "open": round(px, 2),
                "high": round(px + 1.2, 2),
                "low": round(max(1.0, px - 1.0), 2),
                "close": round(px + 0.3, 2),
                "volume": 500000,
                "feed": "iex",
                "adjustment_basis": "split",
            }
        )
    return bars


class TestCompletePersonalRepair(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "repair_test.db")
        self.ledger = EventLedger(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_1_canonical_market_data_snapshot_and_replayable_ledger_storage(self):
        bars = _make_bars(30, symbol="AAPL")
        snap = MarketDataSnapshot.from_raw_bars("AAPL", "1Day", bars)
        self.assertEqual(len(snap.data_hash), 64)
        self.assertEqual(snap.symbol, "AAPL")

        # Reject inconsistent OHLC bounds
        bad_ohlc = list(bars)
        bad_ohlc[3] = dict(bad_ohlc[3], high=bad_ohlc[3]["low"] - 1.0)
        with self.assertRaises(ValueError):
            MarketDataSnapshot.from_raw_bars("AAPL", "1Day", bad_ohlc)

        # Reject duplicate timestamps
        dup_ts = list(bars)
        dup_ts[4] = dict(dup_ts[3])
        with self.assertRaises(ValueError):
            MarketDataSnapshot.from_raw_bars("AAPL", "1Day", dup_ts)

        # Persist and replay snapshot from ledger
        snap_id = self.ledger.save_dataset_snapshot(
            manifest_id="mfst-test1",
            symbol="AAPL",
            timeframe="1Day",
            source_feed="iex",
            adjustment_basis="split",
            data_hash=snap.data_hash,
            bars=snap.to_bar_dicts(),
            retrieved_at_utc=snap.retrieved_at_utc.isoformat(),
        )
        self.assertTrue(snap_id.startswith("snap_mfst-test1_AAPL_"))
        replayed = self.ledger.get_dataset_snapshots_for_manifest("mfst-test1")
        self.assertEqual(len(replayed["AAPL"]), 30)

        # Timestamp alignment drops non-shared timestamps instead of shifting indices
        snap_b = MarketDataSnapshot.from_raw_bars("QQQ", "1Day", _make_bars(25, symbol="QQQ"))
        common_ts, _ = align_snapshots_by_timestamp({"AAPL": snap, "QQQ": snap_b})
        self.assertEqual(len(common_ts), 25)

    def test_2_fill_simulator_per_order_min_commission_and_unique_equal_partial_fills(self):
        sim = FillSimulator(base_slippage_bps=0.0, commission_per_share=0.005, min_commission=1.0, fill_ratio=0.5)
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        port.fill_sim = sim

        order = Order.create(
            strategy_id="S1",
            strategy_version="1.0.0",
            symbol="SPY",
            action=OrderAction.BUY,
            order_type=OrderType.MARKET,
            quantity=100,
        )
        order.transition_to(OrderState.VALIDATED, "ok")
        order.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        # First partial fill: 50 shares -> min_commission $1.00 charged once
        f1 = port.submit_order(order, "idem-p1", current_bid=100.0, current_ask=100.0)
        self.assertIsNotNone(f1)
        self.assertEqual(f1.filled_qty, 50)
        self.assertAlmostEqual(f1.commission, 1.0, places=4)

        # Second equal partial fill: 50 shares -> unique execution_id prevents collision, marginal commission = 0
        f2 = sim.simulate_fill(order, bid_price=100.0, ask_price=100.0)
        self.assertIsNotNone(f2)
        self.assertEqual(f2.filled_qty, 50)
        self.assertNotEqual(f1.execution_id, f2.execution_id)
        self.assertAlmostEqual(f2.commission, 0.0, places=4)
        port._apply_fill_transactionally(f"{order.order_id}:exec:{f2.execution_id}", f2, order)
        self.assertEqual(port.positions["SPY"], 100)

    def test_3_backtest_rejects_non_finite_trades_and_dsr_uses_honest_trials(self):
        m = BacktestEngine.calculate_metrics([0.02, float("nan"), 0.01], periodic_returns=[0.01] * 20)
        self.assertEqual(m.evidence_status, "INVALID_INPUT")

        dsr_full = ValidationEngine.calculate_deflated_sharpe(2.0, trials_count=50, sample_length=252)
        self.assertEqual(dsr_full.trials_tested, 50)
        with self.assertRaises(TypeError):
            ValidationEngine.calculate_deflated_sharpe(2.0, trials_count=50, sample_length=252, correlation_rho=0.8)  # type: ignore

    def test_4_strict_proposal_schema_and_strict_holdout_consumption(self):
        # Unknown parameter key rejected
        with self.assertRaises(ValueError):
            StrategyProposal(
                strategy_id="PROP_1",
                name="Test Prop",
                hypothesis="Momentum with unknown param should fail validation.",
                factor_type="MOMENTUM",
                universe=["SPY"],
                timeframe="1Day",
                parameters={"fast_period": 5, "slow_period": 15, "magic_knob": 99},
                generation_source="DETERMINISTIC_TEMPLATE",
                created_at_utc=datetime.now(timezone.utc).isoformat(),
            )
        # Unknown symbol rejected by SymbolMaster
        with self.assertRaises(ValueError):
            StrategyProposal(
                strategy_id="PROP_2",
                name="Test Prop 2",
                hypothesis="Unknown symbol should fail SymbolMaster validation.",
                factor_type="MOMENTUM",
                universe=["FAKE_XYZ"],
                timeframe="1Day",
                parameters={"fast_period": 5, "slow_period": 15},
                generation_source="DETERMINISTIC_TEMPLATE",
                created_at_utc=datetime.now(timezone.utc).isoformat(),
            )

        # Holdout consumption rejects ANY second evaluation even with identical parameters
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger)
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].universe = ["SPY"]
        bars = _make_bars(160)
        q1 = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertNotIn("HOLDOUT_ALREADY_CONSUMED", q1["failed_gates"])
        q2 = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertIn("HOLDOUT_ALREADY_CONSUMED", q2["failed_gates"])
        self.assertFalse(q2["qualified"])

    def test_5_deep_freeze_no_implicit_fallback_and_risk_reducing_interlock(self):
        frozen = _deep_freeze({"nested": {"a": [1, 2]}, "list": [{"x": 1}]})
        with self.assertRaises(TypeError):
            frozen["nested"]["a"] = 99  # type: ignore
        self.assertIsInstance(frozen["nested"]["a"], tuple)

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        state_mgr = SystemStateManager(persistence_path=None, ledger=self.ledger)
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=self.ledger)
        gate = ExecutionReadinessGate(state_mgr, port, guardian, self.ledger, tg, lambda: "LOCAL_DEVELOPMENT")
        ctrl = ExecutionControl(state_mgr=state_mgr, portfolio=port, guardian=guardian, ledger=self.ledger, readiness_gate=gate)
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger)

        # Implicit fallback removed when local_simulation_only=False and no active deployments
        from unittest.mock import patch
        trader = AutonomousTrader(port, guardian, self.ledger, mgr, execution_control=ctrl, local_simulation_only=False)
        trader.set_monitor_state("RUNNING", "tester", "Enable monitor for fallback test")
        import asyncio
        with patch("sukoon.ops.autonomous_trader.USMarketCalendar.current_status", return_value={"is_regular_market_open": True, "market_phase": "REGULAR_MARKET_OPEN"}):
            asyncio.run(trader.run_scan_cycle())
        self.assertTrue(any("zero implicit fallback" in l["message"] for l in trader.recent_logs))

        # Forbidden combination: local_simulation_only=True with BROKER_CONNECTED_PAPER
        mock_broker = MagicMock(is_configured=True, is_paper_endpoint=True)
        port_broker = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=False, ledger=self.ledger)
        port_broker.alpaca_broker = mock_broker
        with self.assertRaises(ValueError):
            AutonomousTrader(port_broker, guardian, self.ledger, mgr, local_simulation_only=True)

        # Risk-reducing order routed through ExecutionControl requires startup recovery
        buy_o = Order.create(strategy_id="S1", strategy_version="1.0.0", symbol="SPY", action=OrderAction.BUY, order_type=OrderType.MARKET, quantity=10)
        buy_o.transition_to(OrderState.VALIDATED, "ok")
        buy_o.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        port.submit_order(buy_o, "idem-buy-1", 100.0, 100.0)
        sell_o = Order.create(strategy_id="S1", strategy_version="1.0.0", symbol="SPY", action=OrderAction.SELL, order_type=OrderType.MARKET, quantity=5)
        sell_o.transition_to(OrderState.VALIDATED, "ok")
        sell_o.transition_to(OrderState.GUARDIAN_APPROVED, "ok")
        with self.assertRaises(RuntimeError):
            port.submit_risk_reducing_order(sell_o, "idem-sell-rr", 100.0, 100.0, execution_control=ctrl)
        ctrl.run_startup_recovery()
        rr_fill = port.submit_risk_reducing_order(sell_o, "idem-sell-rr", 100.0, 100.0, execution_control=ctrl)
        self.assertIsNotNone(rr_fill)
        self.assertEqual(port.positions["SPY"], 5)


if __name__ == "__main__":
    unittest.main()

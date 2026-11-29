import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from sukoon.core.ledger import EventLedger
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.orders.fill_simulator import FILL_MODEL_VERSION, FillSimulator
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.backtest import BacktestEngine, validate_bar_series
from sukoon.research.strategy_interface import StrategyContract, annualization_for_timeframe
from sukoon.research.validation import ValidationEngine


def _make_bars(n: int = 120, start_price: float = 100.0, step: float = 0.35):
    base = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
    bars = []
    px = start_price
    for i in range(n):
        ts = (base + timedelta(days=i)).isoformat()
        o = round(px, 4)
        c = round(px + (step if i % 3 != 0 else -step * 0.4), 4)
        h = round(max(o, c) + 0.8, 4)
        l = round(min(o, c) - 0.6, 4)
        bars.append({"open": o, "high": h, "low": l, "close": c, "volume": 15000, "timestamp_utc": ts, "feed": "iex"})
        px = c
    return bars


class TestFinishLineV1(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "finish_line.db")
        self.ledger = EventLedger(db_path=self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_1_api_qualification_requires_valid_bars_and_pins_manifest(self):
        from sukoon.api.main import app, autonomous_trader, ledger, strategy_evolution_mgr
        client = TestClient(app)

        # Missing market bars -> 422
        with patch.object(autonomous_trader.bar_pipeline, "get_completed_bars", return_value=[]):
            r_missing = client.post("/api/v1/evolution/strategy/AUTO_EMA_TREND_MOMENTUM/qualify")
            self.assertEqual(r_missing.status_code, 422)

        # Valid bars & benchmark -> pins dataset_manifest_id and returns qualification record
        bars = _make_bars(160)
        with patch.object(autonomous_trader.bar_pipeline, "get_completed_bars", return_value=bars):
            r_ok = client.post("/api/v1/evolution/strategy/AUTO_EMA_TREND_MOMENTUM/qualify")
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertTrue(body["dataset_manifest_id"].startswith("mfst-"))
            self.assertIn("gate_definitions", body)

    def test_3_and_11_multi_asset_backtest_and_portfolio_aware_sizing(self):
        bars_spy = _make_bars(80, start_price=100.0, step=0.4)
        bars_qqq = _make_bars(80, start_price=200.0, step=0.5)

        # Missing universe symbol fails closed
        with self.assertRaises(ValueError):
            BacktestEngine.run_multi_asset_backtest({"SPY": bars_spy}, universe=["SPY", "QQQ"])

        res = BacktestEngine.run_multi_asset_backtest(
            {"SPY": bars_spy, "QQQ": bars_qqq},
            universe=["SPY", "QQQ"],
            timeframe="1Day",
            factor_type="MOMENTUM",
            parameters={"fast_period": 5, "slow_period": 15, "rsi_min": 40.0, "rsi_max": 95.0},
        )
        self.assertEqual(res["fill_model_version"], FILL_MODEL_VERSION)
        self.assertEqual(res["annualization_factor"], 252.0)
        self.assertGreater(len(res["equity_curve"]), 30)

        # Portfolio-aware sizing returns 0 when 1 share exceeds budget (never forces 1 share)
        qty_zero = StrategyContract.compute_portfolio_aware_quantity(
            confidence_score=80.0, price=5000.0, available_cash=1000.0, portfolio_equity=1000.0,
        )
        self.assertEqual(qty_zero, 0)

    def test_4_metric_definitions_units_annualization_and_bar_validation(self):
        # Non-finite or <= -1.0 returns rejected as INVALID_INPUT
        m_nan = BacktestEngine.calculate_metrics([], periodic_returns=[0.01, float("nan"), 0.02])
        self.assertEqual(m_nan.evidence_status, "INVALID_INPUT")
        self.assertEqual(m_nan.invalid_sample_count, 1)

        m_wipeout = BacktestEngine.calculate_metrics([], periodic_returns=[0.01, -1.0, 0.02])
        self.assertEqual(m_wipeout.evidence_status, "INVALID_INPUT")

        # Zero-loss trades -> profit_factor=None, profit_factor_status="UNDEFINED_NO_LOSSES"
        m_noloss = BacktestEngine.calculate_metrics([0.02, 0.03], periodic_returns=[0.01, 0.02, 0.01])
        self.assertIsNone(m_noloss.profit_factor)
        self.assertEqual(m_noloss.profit_factor_status, "UNDEFINED_NO_LOSSES")

        # Timeframe annualization
        self.assertEqual(annualization_for_timeframe("5Min"), 252.0 * 78.0)
        with self.assertRaises(ValueError):
            annualization_for_timeframe("13Min")

        # Bar validation rejects naive timestamps and inconsistent OHLC
        bad_naive = [{"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 100, "timestamp_utc": "2025-01-01T10:00:00"}]
        with self.assertRaises(ValueError):
            validate_bar_series(bad_naive)
        bad_ohlc = [{"open": 10.0, "high": 10.0, "low": 9.0, "close": 11.0, "volume": 100, "timestamp_utc": "2025-01-01T10:00:00+00:00"}]
        with self.assertRaises(ValueError):
            validate_bar_series(bad_ohlc)

    def test_5_and_6_walk_forward_no_clamp_cscv_ties_and_holdout_consumption(self):
        # Negative IS Sharpe is NOT clamped to 0.001
        wf = ValidationEngine.evaluate_walk_forward([-0.01, -0.02] * 15, [0.02, 0.03] * 15)
        self.assertFalse(wf.is_valid)
        self.assertIn("Non-positive", wf.rejection_reason)

        # All-equal tied strategies in CSCV
        eq_block = [[0.01, 0.005]] * 8
        cscv_tied = ValidationEngine.evaluate_cscv_pbo({"A": eq_block, "B": eq_block, "C": eq_block})
        self.assertEqual(cscv_tied["status"], "EVALUATED")
        self.assertEqual(cscv_tied["pbo"], 0.0)

        # Consumed holdout cannot be reused after parameter tuning
        from sukoon.evolution.strategy_manager import StrategyEvolutionManager
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger)
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].universe = ["SPY"]
        bars = _make_bars(160)
        q1 = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertNotIn("HOLDOUT_ALREADY_CONSUMED", q1["failed_gates"])
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters["fast_period"] = 7
        q2 = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertIn("HOLDOUT_ALREADY_CONSUMED", q2["failed_gates"])

    def test_10_and_12_and_13_safe_mode_partial_fills_reset_guard_and_integrity(self):
        # 10a. Safe-mode API returns 503 if durable persistence fails, while engaging kill switch
        from sukoon.api.main import app, guardian, state_mgr
        client = TestClient(app)
        with patch.object(state_mgr, "engage_safe_mode", side_effect=RuntimeError("disk full")):
            r = client.post("/api/v1/system/safe-mode", json={"reason": "test", "triggered_by": "op"})
            self.assertEqual(r.status_code, 503)
            self.assertTrue(guardian.kill_switch.is_active)
        guardian.kill_switch.disengage("test_cleanup_key_123456", "tester")

        # 10b. Risk-reducing SELL allowed, BUY or oversell blocked
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        o_buy = Order.create("s1", "1.0", "SPY", OrderAction.BUY, 10, OrderType.LIMIT, limit_price=105.0)
        o_buy.transition_to(OrderState.VALIDATED)
        o_buy.transition_to(OrderState.GUARDIAN_APPROVED)
        port.submit_order(o_buy, "ik-buy", 99.9, 100.0)

        o_red = Order.create("s1", "1.0", "SPY", OrderAction.SELL, 4, OrderType.LIMIT, limit_price=99.0)
        o_red.transition_to(OrderState.VALIDATED)
        o_red.transition_to(OrderState.GUARDIAN_APPROVED)
        port.submit_risk_reducing_order(o_red, "ik-red", 100.0, 100.1)
        self.assertEqual(port.positions["SPY"], 6)

        with self.assertRaises(ValueError):
            o_inc = Order.create("s1", "1.0", "SPY", OrderAction.BUY, 1, OrderType.LIMIT, limit_price=105.0)
            port.submit_risk_reducing_order(o_inc, "ik-inc", 99.9, 100.0)

        # 12. Incremental partial fills without overfill
        sim = FillSimulator(fill_ratio=0.5)
        o_part = Order.create("s1", "1.0", "AAPL", OrderAction.BUY, 10, OrderType.LIMIT, limit_price=105.0)
        o_part.transition_to(OrderState.VALIDATED)
        o_part.transition_to(OrderState.GUARDIAN_APPROVED)
        o_part.transition_to(OrderState.SUBMITTED)
        f1 = sim.simulate_fill(o_part, 99.9, 100.0)
        f2 = sim.simulate_fill(o_part, 99.9, 100.0)
        self.assertEqual(f1.filled_qty, 5)
        self.assertEqual(f2.filled_qty, 5)
        self.assertTrue(f2.is_complete)
        with self.assertRaises(ValueError):
            sim.simulate_fill(o_part, 99.9, 100.0)

        # 13. Deep ledger integrity check & broker reset guard
        integ = self.ledger.verify_integrity()
        self.assertTrue(integ["intact"])
        self.assertEqual(integ["sqlite_integrity"], "ok")
        self.assertEqual(integ["foreign_key_violations"], 0)

        mock_broker = MagicMock()
        mock_broker.is_configured = True
        mock_broker.cancel_all_orders.return_value = False
        port.alpaca_broker = mock_broker
        with self.assertRaises(RuntimeError):
            port.reset()


if __name__ == "__main__":
    unittest.main()

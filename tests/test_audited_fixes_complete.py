import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from unittest.mock import MagicMock, patch

import httpx
from fastapi import Request

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.api.session_auth import _client_throttle_key
from sukoon.core.convex_store import ConvexStore, get_runtime_build_sha
from sukoon.core.ledger import EventLedger
from sukoon.data.market_data import TimeframeBarPipeline
from sukoon.evolution.strategy_manager import StrategyEvolutionManager
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio, PersistenceError
from sukoon.research.backtest import BacktestEngine
from sukoon.research.validation import ValidationEngine
from tests.test_convex_and_recovery import _InMemoryConvexBackend


def _make_daily_bars(n: int = 120, start_dt: Optional[datetime] = None) -> list:
    dt = start_dt or datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
    bars = []
    price = 100.0
    for i in range(n):
        while dt.weekday() >= 5:
            dt += timedelta(days=1)
        price += 0.35
        bars.append({
            "timestamp_utc": dt.isoformat(),
            "open": round(price - 0.1, 4),
            "high": round(price + 0.4, 4),
            "low": round(price - 0.4, 4),
            "close": round(price, 4),
            "volume": 500_000,
        })
        dt += timedelta(days=1)
    return bars


class TestAuditedFixesComplete(unittest.TestCase):
    def test_optimistic_revision_conflict_and_retry_on_convex_fill(self):
        backend = _InMemoryConvexBackend()
        http_client = httpx.Client(transport=httpx.MockTransport(backend.handler))
        store = ConvexStore(convex_url="https://test-sukoon.convex.cloud", deploy_key="test-key-1234567890", client=http_client)
        ledger = EventLedger(convex_store=store)
        port = PaperPortfolio(initial_cash=50000.0, persistence_path=None, offline_mode=True, ledger=ledger)

        # Simulate external writer bumping state_revision while portfolio holds stale revision=0
        backend.tables["portfolio_state"] = [{
            "account_key": "primary",
            "initial_cash": "50000.0",
            "cash": "50000.0",
            "start_of_day_equity": "50000.0",
            "peak_equity": "50000.0",
            "realized_pnl": "0",
            "total_fees": "0",
            "state_revision": 2,
            "updated_at_utc": "2026-01-01T00:00:00Z",
        }]
        self.assertEqual(port.state_revision, 0)

        o = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 10, OrderType.LIMIT, limit_price=105.0)
        o.transition_to(OrderState.VALIDATED)
        o.transition_to(OrderState.GUARDIAN_APPROVED)
        fill = port.submit_order(o, "idem-rev-1", 100.0, 100.0)
        self.assertIsNotNone(fill)
        self.assertEqual(port.state_revision, 4)
        self.assertEqual(port.positions.get("AAPL"), 10)

    def test_corrupt_order_intent_fails_closed_on_recovery(self):
        backend = _InMemoryConvexBackend()
        backend.tables["order_intents"].append({
            "intent_id": "bad-1",
            "client_order_id": "bad-coid",
            "payload_json": "{not-valid-json",
        })
        http_client = httpx.Client(transport=httpx.MockTransport(backend.handler))
        store = ConvexStore(convex_url="https://test-sukoon.convex.cloud", deploy_key="test-key-1234567890", client=http_client)
        ledger = EventLedger(convex_store=store)
        with self.assertRaises(PersistenceError):
            PaperPortfolio(initial_cash=50000.0, persistence_path=None, offline_mode=True, ledger=ledger)

    def test_build_sha_from_render_git_commit_and_mismatch_rejection(self):
        with patch.dict(os.environ, {"RENDER_GIT_COMMIT": "deadbeef1234567890", "SUKOON_DEPLOY_ENV": "DEPLOYED_PAPER"}, clear=False):
            self.assertEqual(get_runtime_build_sha(), "deadbeef1234567890")

        with patch.dict(os.environ, {"RENDER_GIT_COMMIT": "", "SUKOON_BUILD_SHA": "", "SUKOON_DEPLOY_ENV": "DEPLOYED_PAPER"}, clear=False):
            with self.assertRaises(RuntimeError):
                get_runtime_build_sha()

    def test_market_data_coverage_and_intraday_gap_rejection(self):
        pipe = TimeframeBarPipeline()
        # Only 5 bars for a 45-day window -> must fail with INSUFFICIENT_MARKET_DATA_COVERAGE
        sparse_bars = _make_daily_bars(5, datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc))
        mock_broker = MagicMock()
        mock_broker.is_configured = True
        mock_broker.data_feed = "iex"
        mock_broker.fetch_bars_checked.return_value = MagicMock(
            success=True,
            data={"bars": sparse_bars, "complete": True},
        )
        with self.assertRaises(RuntimeError) as ctx:
            pipe.get_completed_bars(
                mock_broker,
                "SPY",
                timeframe="1Day",
                days=45,
                now_utc=datetime(2025, 2, 18, 21, 0, tzinfo=timezone.utc),
                force_refresh=True,
                require_full_coverage=True,
            )
        self.assertIn("INSUFFICIENT_MARKET_DATA_COVERAGE", str(ctx.exception))

    def test_multi_asset_backtest_net_costs_and_short_rejection(self):
        bars_a = _make_daily_bars(60)
        bars_b = _make_daily_bars(60)
        res = BacktestEngine.run_multi_asset_backtest(
            bars_by_symbol={"AAPL": bars_a, "MSFT": bars_b},
            universe=["AAPL", "MSFT"],
            timeframe="1Day",
            factor_type="MOMENTUM",
            parameters={"fast_period": 5, "slow_period": 20, "rsi_min": 30.0, "rsi_max": 100.0, "take_profit_pct": 10.0, "stop_loss_pct": 5.0},
            initial_capital=100_000.0,
        )
        self.assertGreater(len(res["equity_curve"]), 15)
        self.assertEqual(res["fill_model_version"], "fill_cost_v3")

        # Short SELL entry in cash-long policy must raise ValueError
        with patch("sukoon.research.backtest.StrategyContract.evaluate_entry", return_value=MagicMock(action="SELL")):
            with self.assertRaises(ValueError) as ctx:
                BacktestEngine.run_multi_asset_backtest(
                    bars_by_symbol={"AAPL": bars_a, "MSFT": bars_b},
                    universe=["AAPL", "MSFT"],
                    timeframe="1Day",
                    factor_type="MOMENTUM",
                    parameters={"fast_period": 5, "slow_period": 20, "rsi_min": 40.0, "rsi_max": 90.0, "take_profit_pct": 10.0, "stop_loss_pct": 5.0},
                )
            self.assertIn("SHORT_SELLING_FORBIDDEN_IN_CASH_LONG_POLICY", str(ctx.exception))

    def test_regime_robustness_tracks_continuous_account_hwm_drawdown(self):
        # Craft alternating calm/normal/volatile series where a multi-regime drawdown exceeds 15%
        vols = [0.005, 0.015, 0.030] * 20
        rets = [-0.04 if i >= 15 and i < 22 else 0.005 for i in range(len(vols))]
        rob = ValidationEngine.evaluate_regime_robustness(rets, market_volatility=vols, lookback=10, min_per_regime=10)
        self.assertEqual(rob["status"], "EVALUATED")
        self.assertIn("episode_local_drawdown", rob)
        # Continuous account HWM drawdown exceeds 0.15 even though individual 1-bar regime episodes were smaller
        self.assertGreater(max(rob["regime_max_drawdowns"].values()), 0.15)
        self.assertFalse(rob["is_valid"])

    def test_cf_connecting_ip_validation_ignores_spoofed_xff(self):
        scope_valid = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [
                (b"x-forwarded-for", b"1.2.3.4, 5.6.7.8"),
                (b"cf-connecting-ip", b"203.0.113.42"),
            ],
            "client": ("10.0.0.1", 12345),
        }
        scope_spoofed = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [
                (b"x-forwarded-for", b"9.9.9.9"),
                (b"cf-connecting-ip", b"203.0.113.42"),
            ],
            "client": ("10.0.0.1", 12345),
        }
        scope_invalid_cf = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [
                (b"x-forwarded-for", b"9.9.9.9"),
                (b"cf-connecting-ip", b"not-an-ip"),
            ],
            "client": ("10.0.0.2", 12345),
        }
        with patch.dict(os.environ, {"RENDER": "true"}, clear=False):
            k1 = _client_throttle_key(Request(scope_valid))
            k2 = _client_throttle_key(Request(scope_spoofed))
            k3 = _client_throttle_key(Request(scope_invalid_cf))
            self.assertEqual(k1, k2)
            self.assertNotEqual(k1, k3)


if __name__ == "__main__":
    unittest.main()

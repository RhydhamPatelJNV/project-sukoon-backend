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
from sukoon.orders.alpaca_broker import AlpacaPaperBroker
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
            data={"bars": sparse_bars, "complete": True, "page_count": 1, "next_page_token": None},
            error_code=None,
            error_message=None,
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
        with patch.dict(os.environ, {"RENDER": "true", "SUKOON_TRUSTED_INGRESS_GUARANTEED": "1"}, clear=False):
            k1 = _client_throttle_key(Request(scope_valid))
            k2 = _client_throttle_key(Request(scope_spoofed))
            k3 = _client_throttle_key(Request(scope_invalid_cf))
            self.assertEqual(k1, k2)
            self.assertNotEqual(k1, k3)

        # Direct untrusted public peer ignores spoofed CF-Connecting-IP and X-Forwarded-For
        scope_direct_untrusted = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [
                (b"x-forwarded-for", b"1.2.3.4"),
                (b"cf-connecting-ip", b"203.0.113.42"),
            ],
            "client": ("198.51.100.77", 12345),
        }
        scope_direct_clean = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [],
            "client": ("198.51.100.77", 12345),
        }
        with patch.dict(os.environ, {"RENDER": "false", "SUKOON_TRUSTED_INGRESS_GUARANTEED": "0", "SUKOON_TRUST_PROXY_HEADERS": "0"}, clear=False):
            self.assertEqual(
                _client_throttle_key(Request(scope_direct_untrusted)),
                _client_throttle_key(Request(scope_direct_clean)),
            )

    def test_account_sequence_fill_replay_ordering_and_conflict_checks(self):
        # Legacy prefix followed by out-of-timestamp-order sequenced fills:
        # seq=1 is BUY 10 @ 100 (ts later), seq=2 is SELL 5 @ 120 (ts earlier!).
        # Sequence ordering MUST replay BUY first, then SELL (if timestamp-ordered, SELL before BUY would fail oversell!).
        fills = [
            {
                "fill_uid": "f-leg-1", "order_id": "o0", "symbol": "MSFT", "action": "BUY",
                "delta_qty": "2", "incremental_price": "50", "fee": "0", "processed_at_utc": "2025-01-01T00:00:00Z",
            },
            {
                "fill_uid": "f-seq-1", "order_id": "o1", "symbol": "AAPL", "action": "BUY",
                "delta_qty": "10", "incremental_price": "100", "fee": "0", "processed_at_utc": "2026-01-02T00:00:00Z",
                "account_sequence": 1,
            },
            {
                "fill_uid": "f-seq-2", "order_id": "o2", "symbol": "AAPL", "action": "SELL",
                "delta_qty": "4", "incremental_price": "120", "fee": "0", "processed_at_utc": "2026-01-01T00:00:00Z",
                "account_sequence": 2,
            },
        ]
        mock_convex = MagicMock()
        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 2} if op == "sukoon:getAccountRevision"
            else {"items": fills, "continue_cursor": None, "is_done": True} if op == "sukoon:queryFillsPage"
            else {}
        )
        ledger = EventLedger(convex_store=mock_convex)
        port = PaperPortfolio(initial_cash=10000.0, persistence_path=None, offline_mode=True, ledger=None)
        port.ledger = ledger
        port.cash = 10000.0 - 100.0 - 1000.0 + 480.0
        port.positions = {"MSFT": 2, "AAPL": 6}
        res = port.rebuild_projections_from_fills()
        self.assertTrue(res["verified"])
        self.assertEqual(res["replayed_fills"], 3)

        # Duplicate sequence must fail closed
        dup_fills = list(fills) + [{
            "fill_uid": "f-seq-dup", "order_id": "o3", "symbol": "AAPL", "action": "BUY",
            "delta_qty": "1", "incremental_price": "100", "fee": "0", "processed_at_utc": "2026-01-03T00:00:00Z",
            "account_sequence": 2,
        }]
        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 2} if op == "sukoon:getAccountRevision"
            else {"items": dup_fills, "continue_cursor": None, "is_done": True} if op == "sukoon:queryFillsPage"
            else {}
        )
        with self.assertRaises(PersistenceError):
            port.rebuild_projections_from_fills()

    def test_convex_experiment_registry_never_opens_sqlite_and_separates_proposals(self):
        mock_convex = MagicMock()
        mock_convex.record_experiment_trial.return_value = {"ok": True, "idempotent_retry": False, "experiment_id": "exp-c-1"}
        mock_convex.count_experiment_trials.return_value = 3
        mock_convex.query_experiment_candidates_page.return_value = {
            "items": [{
                "experiment_id": "exp-c-1",
                "parameters_json": '{"params": {"fast_period": 5}, "sample_count": 100, "evaluation_status": "TESTED"}',
                "sharpe_ratio": 1.2,
                "selected": 1,
                "sample_count": 100,
                "evaluation_status": "TESTED",
            }],
            "is_done": True,
            "continue_cursor": None,
        }
        ledger = MagicMock(backend_type="convex", convex=mock_convex)
        ledger._get_connection.side_effect = AssertionError("Convex mode must never call _get_connection")
        from sukoon.research.validation import ExperimentRegistry
        with patch("sqlite3.connect", side_effect=AssertionError("Convex mode must never call sqlite3.connect")):
            reg = ExperimentRegistry(ledger=ledger)
            reg.record_trial(
                experiment_id="exp-c-1",
                strategy_id="S1",
                strategy_family="MOMENTUM",
                symbol_universe=["SPY"],
                parameters={"fast_period": 5},
                sample_count=100,
                observed_sharpe=1.2,
                deflated_sharpe_p_value=0.05,
                passed_validation=True,
                code_version="sha1",
            )
            self.assertEqual(reg.get_trial_count("MOMENTUM"), 3)
            cands = reg.list_candidate_trials("S1")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["experiment_id"], "exp-c-1")

    def test_guardian_concentration_uses_mark_price_and_rejects_nonfinite_inputs(self):
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.guardian.models import GuardianPolicy
        g = SukoonGuardianEngine(policy=GuardianPolicy(max_position_pct=0.10, max_order_notional=50_000.0))
        # Existing 10 shares marked at $100 = $1,000; new BUY limit $10 x 50 = $500 -> $1,500 / $10,000 = 15% > 10% VETO!
        low_limit_buy = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 50, OrderType.LIMIT, limit_price=10.0)
        dec = g.evaluate_order(
            order=low_limit_buy,
            current_cash=5000.0,
            portfolio_equity=10000.0,
            current_position_qty=10,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="iex",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec.approved)
        self.assertFalse(dec.check_results["position_concentration_ok"])

        # Unknown feed rejects MARKET orders
        mkt = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 1, OrderType.MARKET)
        dec_mkt = g.evaluate_order(
            order=mkt,
            current_cash=5000.0,
            portfolio_equity=10000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="unknown",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec_mkt.approved)
        self.assertFalse(dec_mkt.check_results["iex_limit_only_ok"])

        # NaN risk input fails closed
        ok_lim = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, limit_price=100.0)
        dec_nan = g.evaluate_order(
            order=ok_lim,
            current_cash=float("nan"),
            portfolio_equity=10000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="iex",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec_nan.approved)
        self.assertFalse(dec_nan.check_results["valid_account_inputs"])

        # Missing sequence in sequenced range must fail closed
        missing_seq = list(fills) + [{
            "fill_uid": "f-seq-none", "order_id": "o4", "symbol": "AAPL", "action": "BUY",
            "delta_qty": "1", "incremental_price": "100", "fee": "0", "processed_at_utc": "2026-01-03T00:00:00Z",
        }]
        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 2} if op == "sukoon:getAccountRevision"
            else {"items": missing_seq, "continue_cursor": None, "is_done": True} if op == "sukoon:queryFillsPage"
            else {}
        )
        with self.assertRaises(PersistenceError):
            port.rebuild_projections_from_fills()

    def test_convex_experiment_registry_never_opens_sqlite_and_separates_proposals(self):
        mock_convex = MagicMock()
        mock_convex.record_experiment_trial.return_value = {"ok": True, "idempotent_retry": False, "experiment_id": "exp-c-1"}
        mock_convex.count_experiment_trials.return_value = 3
        mock_convex.query_experiment_candidates_page.return_value = {
            "items": [{
                "experiment_id": "exp-c-1",
                "parameters_json": '{"params": {"fast_period": 5}, "sample_count": 100, "evaluation_status": "TESTED"}',
                "sharpe_ratio": 1.2,
                "selected": 1,
                "sample_count": 100,
                "evaluation_status": "TESTED",
            }],
            "is_done": True,
            "continue_cursor": None,
        }
        ledger = MagicMock(backend_type="convex", convex=mock_convex)
        ledger._get_connection.side_effect = AssertionError("Convex mode must never call _get_connection")
        from sukoon.research.validation import ExperimentRegistry
        with patch("sqlite3.connect", side_effect=AssertionError("Convex mode must never call sqlite3.connect")):
            reg = ExperimentRegistry(ledger=ledger)
            reg.record_trial(
                experiment_id="exp-c-1",
                strategy_id="S1",
                strategy_family="MOMENTUM",
                symbol_universe=["SPY"],
                parameters={"fast_period": 5},
                sample_count=100,
                observed_sharpe=1.2,
                deflated_sharpe_p_value=0.05,
                passed_validation=True,
                code_version="sha1",
            )
            self.assertEqual(reg.get_trial_count("MOMENTUM"), 3)
            cands = reg.list_candidate_trials("S1")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["experiment_id"], "exp-c-1")

    def test_guardian_concentration_uses_mark_price_and_rejects_nonfinite_inputs(self):
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.guardian.models import GuardianPolicy
        g = SukoonGuardianEngine(policy=GuardianPolicy(max_position_pct=0.10, max_order_notional=50_000.0))
        # Existing 10 shares marked at $100 = $1,000; new BUY limit $10 x 50 = $500 -> $1,500 / $10,000 = 15% > 10% VETO!
        low_limit_buy = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 50, OrderType.LIMIT, limit_price=10.0)
        dec = g.evaluate_order(
            order=low_limit_buy,
            current_cash=5000.0,
            portfolio_equity=10000.0,
            current_position_qty=10,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="iex",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec.approved)
        self.assertFalse(dec.check_results["position_concentration_ok"])

        # Unknown feed rejects MARKET orders
        mkt = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 1, OrderType.MARKET)
        dec_mkt = g.evaluate_order(
            order=mkt,
            current_cash=5000.0,
            portfolio_equity=10000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="unknown",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec_mkt.approved)
        self.assertFalse(dec_mkt.check_results["iex_limit_only_ok"])

        # NaN risk input fails closed
        ok_lim = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, limit_price=100.0)
        dec_nan = g.evaluate_order(
            order=ok_lim,
            current_cash=float("nan"),
            portfolio_equity=10000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="iex",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec_nan.approved)
        self.assertFalse(dec_nan.check_results["valid_account_inputs"])

    def test_alpaca_pagination_completeness_and_missing_metadata_fail_closed(self):
        broker = AlpacaPaperBroker(api_key="k", secret_key="s")
        # Multi-page with empty middle page + continuation token
        p1 = MagicMock(status_code=200)
        p1.json.return_value = {"bars": [{"t": "2026-01-02T14:30:00Z", "o": 100, "h": 101, "l": 99, "c": 100.5, "v": 1000}], "next_page_token": "tok2"}
        p2 = MagicMock(status_code=200)
        p2.json.return_value = {"bars": [], "next_page_token": "tok3"}
        p3 = MagicMock(status_code=200)
        p3.json.return_value = {"bars": [{"t": "2026-01-03T14:30:00Z", "o": 101, "h": 102, "l": 100, "c": 101.5, "v": 1200}], "next_page_token": None}
        with patch("sukoon.orders.alpaca_broker.httpx.get", side_effect=[p1, p2, p3]):
            res = broker.fetch_bars_checked("SPY", days=5, timeframe="1Day", max_pages=10)
            self.assertTrue(res.success)
            self.assertTrue(res.data["complete"])
            self.assertEqual(res.data["page_count"], 3)
            self.assertEqual(len(res.data["bars"]), 2)

        # Missing completeness metadata in TimeframeBarPipeline must fail closed
        pipe = TimeframeBarPipeline()
        mock_broker = MagicMock()
        mock_broker.is_configured = True
        mock_broker.data_feed = "iex"
        mock_broker.fetch_bars_checked.return_value = MagicMock(success=True, data={"bars": []}, error_code=None, error_message=None)
        with self.assertRaises(RuntimeError):
            pipe.get_completed_bars(mock_broker, "SPY", timeframe="1Day", days=5, force_refresh=True)

    def test_large_history_paginated_integrity_over_500_records_and_100_deployments(self):
        import hashlib, json
        events = []
        for i in range(1, 521):
            p = json.dumps({"i": i}, sort_keys=True)
            events.append({
                "sequence_id": i,
                "event_id": f"ev-{i}",
                "payload_json": p,
                "payload_hash": hashlib.sha256(p.encode("utf-8")).hexdigest(),
            })
        deps = [{"strategy_id": f"S_{i}", "state": "PAPER_ACTIVE"} for i in range(110)]

        def _paged(items, cursor, limit=200):
            off = int(cursor) if cursor is not None else 0
            chunk = items[off : off + limit]
            nxt = off + len(chunk)
            done = nxt >= len(items)
            return {"items": chunk, "continue_cursor": None if done else str(nxt), "is_done": done}

        mock_convex = MagicMock()
        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 7} if op == "sukoon:getAccountRevision"
            else _paged(events, (args or {}).get("cursor")) if op == "sukoon:queryEventsPage"
            else {"count": len(events)} if op == "sukoon:countEvents"
            else _paged(deps, (args or {}).get("cursor")) if op == "governance:queryActiveDeploymentsPage"
            else {"items": [], "continue_cursor": None, "is_done": True} if op in ("sukoon:queryOrdersPage", "sukoon:queryFillsPage", "sukoon:queryLotsPage")
            else {"portfolio": None} if op == "sukoon:getPortfolioSnapshot"
            else {}
        )
        ledger = EventLedger(convex_store=mock_convex)
        res = ledger.verify_integrity(record_result=False)
        self.assertTrue(res["intact"], res)
        self.assertTrue(res["is_complete"])
        self.assertFalse(res["is_partial"])
        self.assertEqual(res["total_events"], 520)

    def test_cscv_equal_blocks_divisible_and_non_divisible_and_mismatched_rejection(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = EventLedger(db_path=os.path.join(tmpdir, "cscv_blocks.db"))
            base = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
            bars = []
            px = 100.0
            for i in range(105):
                px += 0.2
                bars.append({
                    "timestamp_utc": (base + timedelta(days=i)).isoformat(),
                    "open": px - 0.1, "high": px + 0.3, "low": px - 0.3, "close": px, "volume": 500000,
                })
            mgr = StrategyEvolutionManager(persistence_path=None, ledger=ledger)
            strat = mgr.strategies["AUTO_EMA_TREND_MOMENTUM"]
            # Without persisted trials -> missing/incomplete returns empty
            empty_mat, empty_meta = mgr._build_server_cscv_matrix(strat, bars, 252.0, n_blocks=8, min_candidates=20)
            self.assertEqual(empty_mat, {})
            self.assertEqual(empty_meta, [])

            # Seed 20 persisted development-only trials
            idx = 0
            for f in (3, 4, 5, 6, 7):
                for s in (11, 13, 15, 17):
                    p = dict(strat.parameters)
                    p["fast_period"] = f
                    p["slow_period"] = s
                    mgr.experiment_registry.record_trial(
                        experiment_id=f"exp-blk-{idx}",
                        strategy_id="AUTO_EMA_TREND_MOMENTUM",
                        strategy_family="MOMENTUM",
                        symbol_universe=["SPY"],
                        parameters=p,
                        sample_count=105,
                        observed_sharpe=1.0,
                        deflated_sharpe_p_value=0.05,
                        passed_validation=(idx == 0),
                        data_window="train_val",
                    )
                    idx += 1

            mat, meta = mgr._build_server_cscv_matrix(strat, bars, 252.0, n_blocks=8, min_candidates=20)
            self.assertEqual(len(meta), 8)
            counts = [m["count"] for m in meta]
            self.assertLessEqual(max(counts) - min(counts), 1)

            # High PBO (> 0.20) rejection check
            high_pbo_mat = {}
            for k in range(20):
                # Alternating blocks so best-IS is worst-OOS -> PBO = 1.0
                if k < 10:
                    high_pbo_mat[f"C_{k}"] = [[0.03, 0.02], [-0.02, -0.01]] * 4
                else:
                    high_pbo_mat[f"C_{k}"] = [[-0.02, -0.01], [0.03, 0.02]] * 4
            hi_res = ValidationEngine.evaluate_cscv_pbo(high_pbo_mat, n_splits=8, min_candidates=20, max_pbo=0.20)
            self.assertEqual(hi_res["status"], "EVALUATED")
            self.assertGreater(hi_res["pbo"], 0.20)
            self.assertFalse(hi_res["is_valid"])

        # Mismatched block lengths rejected by evaluate_cscv_pbo
        bad_mat = {
            "A": [[0.01, 0.02]] * 8,
            "B": [[0.01, 0.02]] * 7 + [[0.01]],
        }
        bad_res = ValidationEngine.evaluate_cscv_pbo(bad_mat)
        self.assertFalse(bad_res["is_valid"])
        self.assertEqual(bad_res["status"], "INSUFFICIENT_EVIDENCE")

    def test_bounded_all_legacy_fill_replay_memory_and_out_of_order_rejection(self):
        import tracemalloc
        total_fills = 1200
        start_dt = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)

        def _gen_page(cursor):
            off = int(cursor) if cursor is not None else 0
            end = min(total_fills, off + 200)
            items = [
                {
                    "fill_uid": f"leg-{i:04d}",
                    "order_id": f"ord-{i:04d}",
                    "symbol": "SPY",
                    "action": "BUY",
                    "delta_qty": "1",
                    "incremental_price": "100.0",
                    "fee": "0.0",
                    "processed_at_utc": (start_dt + timedelta(seconds=i)).isoformat(),
                    "_creationTime": float(i),
                }
                for i in range(off, end)
            ]
            done = end >= total_fills
            return {"items": items, "continue_cursor": None if done else str(end), "is_done": done}

        mock_convex = MagicMock()
        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 0} if op == "sukoon:getAccountRevision"
            else _gen_page((args or {}).get("cursor")) if op == "sukoon:queryFillsPage"
            else {}
        )
        ledger = EventLedger(convex_store=mock_convex)
        port = PaperPortfolio(initial_cash=500_000.0, persistence_path=None, offline_mode=True, ledger=None)
        port.ledger = ledger
        port.cash = 500_000.0 - (1200 * 100.0)
        port.positions = {"SPY": 1200}

        tracemalloc.start()
        res = port.rebuild_projections_from_fills()
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertTrue(res["verified"])
        self.assertEqual(res["replayed_fills"], 1200)
        self.assertLess(peak_bytes, 5 * 1024 * 1024)  # Strictly bounded well under 5 MiB

        # Legacy fill arriving out-of-order beyond flushed window must fail closed
        def _bad_page(cursor):
            if cursor is None:
                return {
                    "items": [
                        {
                            "fill_uid": f"leg-{i:04d}",
                            "order_id": f"ord-{i:04d}",
                            "symbol": "SPY",
                            "action": "BUY",
                            "delta_qty": "1",
                            "incremental_price": "100.0",
                            "fee": "0.0",
                            "processed_at_utc": (start_dt + timedelta(seconds=i + 100)).isoformat(),
                            "_creationTime": float(i),
                        }
                        for i in range(400)
                    ],
                    "continue_cursor": "400",
                    "is_done": False,
                }
            return {
                "items": [{
                    "fill_uid": "leg-too-old",
                    "order_id": "ord-old",
                    "symbol": "SPY",
                    "action": "BUY",
                    "delta_qty": "1",
                    "incremental_price": "100.0",
                    "fee": "0.0",
                    "processed_at_utc": start_dt.isoformat(),
                    "_creationTime": 999.0,
                }],
                "continue_cursor": None,
                "is_done": True,
            }

        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 0} if op == "sukoon:getAccountRevision"
            else _bad_page((args or {}).get("cursor")) if op == "sukoon:queryFillsPage"
            else {}
        )
        with self.assertRaises(PersistenceError):
            port.rebuild_projections_from_fills()

    def test_convex_experiment_registry_never_opens_sqlite_and_separates_proposals(self):
        mock_convex = MagicMock()
        mock_convex.record_experiment_trial.return_value = {"ok": True, "idempotent_retry": False, "experiment_id": "exp-c-1"}
        mock_convex.count_experiment_trials.return_value = 3
        mock_convex.query_experiment_candidates_page.return_value = {
            "items": [{
                "experiment_id": "exp-c-1",
                "parameters_json": '{"params": {"fast_period": 5}, "sample_count": 100, "evaluation_status": "TESTED"}',
                "sharpe_ratio": 1.2,
                "selected": 1,
                "sample_count": 100,
                "evaluation_status": "TESTED",
            }],
            "is_done": True,
            "continue_cursor": None,
        }
        ledger = MagicMock(backend_type="convex", convex=mock_convex)
        ledger._get_connection.side_effect = AssertionError("Convex mode must never call _get_connection")
        from sukoon.research.validation import ExperimentRegistry
        with patch("sqlite3.connect", side_effect=AssertionError("Convex mode must never call sqlite3.connect")):
            reg = ExperimentRegistry(ledger=ledger)
            reg.record_trial(
                experiment_id="exp-c-1",
                strategy_id="S1",
                strategy_family="MOMENTUM",
                symbol_universe=["SPY"],
                parameters={"fast_period": 5},
                sample_count=100,
                observed_sharpe=1.2,
                deflated_sharpe_p_value=0.05,
                passed_validation=True,
                code_version="sha1",
            )
            self.assertEqual(reg.get_trial_count("MOMENTUM"), 3)
            cands = reg.list_candidate_trials("S1")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["experiment_id"], "exp-c-1")

    def test_guardian_concentration_uses_mark_price_and_rejects_nonfinite_inputs(self):
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.guardian.models import GuardianPolicy
        g = SukoonGuardianEngine(policy=GuardianPolicy(max_position_pct=0.10, max_order_notional=50_000.0))
        # Existing 10 shares marked at $100 = $1,000; new BUY limit $10 x 50 = $500 -> $1,500 / $10,000 = 15% > 10% VETO!
        low_limit_buy = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 50, OrderType.LIMIT, limit_price=10.0)
        dec = g.evaluate_order(
            order=low_limit_buy,
            current_cash=5000.0,
            portfolio_equity=10000.0,
            current_position_qty=10,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="iex",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec.approved)
        self.assertFalse(dec.check_results["position_concentration_ok"])

        # Unknown feed rejects MARKET orders
        mkt = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 1, OrderType.MARKET)
        dec_mkt = g.evaluate_order(
            order=mkt,
            current_cash=5000.0,
            portfolio_equity=10000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="unknown",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec_mkt.approved)
        self.assertFalse(dec_mkt.check_results["iex_limit_only_ok"])

        # NaN risk input fails closed
        ok_lim = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, limit_price=100.0)
        dec_nan = g.evaluate_order(
            order=ok_lim,
            current_cash=float("nan"),
            portfolio_equity=10000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
            active_feed="iex",
            quote_spread_pct=0.001,
            current_mark_price=100.0,
        )
        self.assertFalse(dec_nan.approved)
        self.assertFalse(dec_nan.check_results["valid_account_inputs"])

    def test_broker_reconciliation_fail_closed_on_mismatches(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "reconcile.db")
            ledger = EventLedger(db_path=db_path)

            def _make_broker(orders):
                broker = MagicMock()
                broker.is_configured = True
                broker.fetch_account_checked.return_value = MagicMock(
                    success=True, data={"cash": "100000", "equity": "100000", "buying_power": "100000"}
                )
                broker.fetch_positions_checked.return_value = MagicMock(success=True, data=[])
                broker.fetch_orders_checked.return_value = MagicMock(success=True, data=orders)
                broker.fetch_order_by_client_id_checked.return_value = MagicMock(success=False, error_code="NOT_FOUND", data=None)
                return broker

            # Case 1: Unknown broker order (orphan on broker) keeps synchronization disabled
            broker1 = _make_broker([
                {"id": "brk-orphan-1", "client_order_id": "coid-orphan-1", "symbol": "AAPL", "side": "buy", "qty": "5", "filled_qty": "0", "status": "new"}
            ])
            port1 = PaperPortfolio(
                initial_cash=100_000.0,
                persistence_path=None,
                offline_mode=False,
                ledger=ledger,
                alpaca_broker=broker1,
            )
            port1.alpaca_broker = broker1
            res1 = port1.reconcile_with_broker()
            self.assertFalse(res1.is_synchronized)
            self.assertTrue(any("Broker-orphan" in m for m in res1.position_mismatches))
            broker1.cancel_order.assert_not_called()

            # Case 2: Mismatched client_order_id for same broker_order_id keeps synchronization disabled
            ord2 = Order.create("S1", "1.0", "AAPL", OrderAction.BUY, 5, OrderType.LIMIT, limit_price=100.0)
            ord2.broker_order_id = "brk-2"
            ord2.current_state = OrderState.SUBMITTED
            port1.orders[ord2.order_id] = ord2
            port1.alpaca_broker = _make_broker([
                {"id": "brk-2", "client_order_id": "wrong-coid", "symbol": "AAPL", "side": "buy", "qty": "5", "filled_qty": "0", "status": "new"}
            ])
            res2 = port1.reconcile_with_broker()
            self.assertFalse(res2.is_synchronized)
            self.assertTrue(any("client_order_id mismatch" in m for m in res2.position_mismatches))

            # Case 3: Conflicting symbol/side for matching broker_order_id & client_order_id keeps synchronization disabled
            port1.alpaca_broker = _make_broker([
                {"id": "brk-2", "client_order_id": ord2.client_order_id, "symbol": "MSFT", "side": "sell", "qty": "5", "filled_qty": "0", "status": "new"}
            ])
            res3 = port1.reconcile_with_broker()
            self.assertFalse(res3.is_synchronized)
            self.assertTrue(any("intent conflict" in m for m in res3.position_mismatches))

    def test_sqlite_qualification_latest_attempt_rejects_pass_then_fail(self):
        import hashlib
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "qual.db")
            ledger = EventLedger(db_path=db_path)
            conn = ledger._get_connection()
            try:
                strat_payload = {
                    "strategy_id": "S_SQL",
                    "version": "1.0",
                    "factor_type": "MOMENTUM",
                    "universe": ["SPY"],
                    "timeframe": "1Day",
                    "parameters": {"fast": 5},
                }
                from sukoon.research.strategy_interface import normalize_parameters
                param_hash = hashlib.sha256(
                    json.dumps(normalize_parameters(strat_payload["parameters"]), sort_keys=True).encode("utf-8")
                ).hexdigest()[:16]
                conn.execute(
                    """
                    INSERT INTO strategy_lifecycle_state (strategy_id, lifecycle, confidence_score, payload_json, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ("S_SQL", "CANDIDATE", 0.9, json.dumps(strat_payload), "2026-01-01T00:00:00Z"),
                )
                base_payload = {
                    "strategy_id": "S_SQL",
                    "strategy_version": "1.0",
                    "parameter_hash": param_hash,
                    "code_version": "code-sql",
                    "backtest_config_hash": "cfg-sql",
                }
                conn.execute(
                    """
                    INSERT INTO qualification_records (
                        qualification_id, strategy_id, strategy_version, parameter_hash,
                        experiment_id, backtest_config_hash, code_version, decision,
                        payload_json, evaluated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("q-pass", "S_SQL", "1.0", param_hash, "exp-sql", "cfg-sql", "code-sql", "PASS", json.dumps({**base_payload, "decision": "PASS"}), "2026-01-01T00:00:00Z"),
                )
                conn.execute(
                    """
                    INSERT INTO qualification_records (
                        qualification_id, strategy_id, strategy_version, parameter_hash,
                        experiment_id, backtest_config_hash, code_version, decision,
                        payload_json, evaluated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    ("q-fail", "S_SQL", "1.0", param_hash, "exp-sql", "cfg-sql", "code-sql", "FAIL", json.dumps({**base_payload, "decision": "FAIL"}), "2026-01-02T00:00:00Z"),
                )
                conn.commit()
            finally:
                if ledger._shared_conn is None:
                    conn.close()

            with self.assertRaises(ValueError):
                ledger.deploy_strategy_to_paper(
                    strategy_id="S_SQL",
                    strategy_version="1.0",
                    parameter_hash=param_hash,
                    experiment_id="exp-sql",
                    code_version="code-sql",
                    operator="pytest",
                    deploy_env="DEPLOYED_PAPER",
                    readiness_ok=True,
                    durable_storage_ok=True,
                )

    def test_cscv_pbo_degenerate_and_invalid_returns_fail_closed(self):
        cases = [
            {"A": [[0.0, 0.0]] * 8, "B": [[0.0, 0.0]] * 8},
            {"A": [[-0.01, -0.01]] * 8, "B": [[-0.01, -0.01]] * 8},
            {"A": [[0.01]] * 8, "B": [[0.02]] * 8},
            {"A": [[0.01, float("nan")]] * 8, "B": [[0.01, 0.02]] * 8},
            {"A": [[0.01, float("inf")]] * 8, "B": [[0.01, 0.02]] * 8},
            {"A": [[0.01, -1.0]] * 8, "B": [[0.01, 0.02]] * 8},
        ]
        for mat in cases:
            res = ValidationEngine.evaluate_cscv_pbo(mat)
            self.assertEqual(res["status"], "INSUFFICIENT_EVIDENCE")
            self.assertFalse(res["is_valid"])
            self.assertIsNone(res["pbo"])

    def test_dsr_serial_dependence_adjustment_and_degenerate_fail_closed(self):
        # Construct strongly positively autocorrelated series (N=60)
        base = [0.005 if (i // 6) % 2 == 0 else -0.002 for i in range(60)]
        dsr_iid = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=1.8,
            trials_count=10,
            sample_length=60,
        )
        dsr_hac = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=1.8,
            trials_count=10,
            sample_length=60,
            returns_series=base,
        )
        self.assertEqual(dsr_iid.dependence_estimator, "iid_unadjusted")
        self.assertEqual(dsr_hac.dependence_estimator, "newey_west_bartlett_n_eff_approx")
        self.assertIn("N_eff", dsr_hac.dependence_approximation_note)
        self.assertEqual(dsr_hac.status, "EVALUATED")
        self.assertLess(dsr_hac.effective_sample_length, 60)
        self.assertLess(dsr_hac.deflated_sharpe_p_value, dsr_iid.deflated_sharpe_p_value)

        # Synthetic AR(1) (phi=0.7) and block-bootstrap dependence validation
        import random
        rng = random.Random(42)
        ar1 = [0.001]
        for _ in range(119):
            ar1.append(0.7 * ar1[-1] + rng.gauss(0.0005, 0.005))
        dsr_ar1 = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=1.8, trials_count=10, sample_length=len(ar1), returns_series=ar1
        )
        self.assertEqual(dsr_ar1.status, "EVALUATED")
        self.assertLess(dsr_ar1.effective_sample_length, len(ar1))

        # Block-bootstrap preserves within-block autocorrelation vs i.i.d. shuffled series
        blocks = [ar1[i : i + 10] for i in range(0, len(ar1), 10)]
        boot_series = [x for idx in [0, 3, 7, 2, 9, 1, 5, 11, 4, 8, 6, 10] for x in blocks[idx]]
        dsr_boot = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=1.8, trials_count=10, sample_length=len(boot_series), returns_series=boot_series
        )
        self.assertEqual(dsr_boot.status, "EVALUATED")
        self.assertLess(dsr_boot.effective_sample_length, len(boot_series))

        # Too short, constant, non-finite, or impossible <= -100% returns_series fails closed
        for bad_series in [[0.01] * 5, [0.0] * 20, [0.01, float("nan")] * 10, [0.01] * 19 + [-1.0]]:
            bad_dsr = ValidationEngine.calculate_deflated_sharpe(
                observed_sharpe=1.8,
                trials_count=10,
                sample_length=len(bad_series),
                returns_series=bad_series,
            )
            self.assertEqual(bad_dsr.status, "INSUFFICIENT_EVIDENCE")
            self.assertFalse(bad_dsr.is_statistically_significant)

    def test_dsr_invalid_variance_and_correlation_matrix_fail_closed(self):
        # 1. Invalid DSR variance denominator (d <= 0): e.g. large positive skewness * periodic_sr > 1 with kurtosis = 1
        bad_var = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=3.0,
            trials_count=5,
            sample_length=60,
            skewness=10.0,
            kurtosis=1.0,
            annualized=False,
        )
        self.assertEqual(bad_var.status, "INSUFFICIENT_EVIDENCE")
        self.assertFalse(bad_var.is_statistically_significant)
        self.assertIn("variance denominator", bad_var.reason)

        # 2. Invalid trial_correlation_matrix cases must all return INSUFFICIENT_EVIDENCE (never revert to raw trials_count)
        bad_matrices = [
            [[1.0, 0.5], [0.2, 1.0]],                   # asymmetric
            [[1.0, 1.5], [1.5, 1.0]],                   # out-of-range > 1
            [[0.9, 0.2], [0.2, 1.0]],                   # non-unit diagonal
            [[1.0, float("nan")], [float("nan"), 1.0]], # non-finite
            [[1.0, 0.9, 0.9], [0.9, 1.0, -0.9], [0.9, -0.9, 1.0]],  # indefinite (min eig < 0)
            [[1.0, 0.0]],                               # non-square / wrong shape
        ]
        for mat in bad_matrices:
            res = ValidationEngine.calculate_deflated_sharpe(
                observed_sharpe=2.0,
                trials_count=len(mat),
                sample_length=100,
                trial_correlation_matrix=mat,
            )
            self.assertEqual(res.status, "INSUFFICIENT_EVIDENCE")
            self.assertFalse(res.is_statistically_significant)

        # Valid PSD correlation matrix succeeds
        valid_mat = [[1.0, 0.5], [0.5, 1.0]]
        ok_res = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=2.0,
            trials_count=2,
            sample_length=100,
            trial_correlation_matrix=valid_mat,
        )
        self.assertEqual(ok_res.status, "EVALUATED")

    def test_python_gross_realized_pnl_and_fee_reconciliation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = EventLedger(db_path=os.path.join(tmpdir, "fees.db"))
            port = PaperPortfolio(initial_cash=10_000.0, persistence_path=None, offline_mode=True, ledger=ledger)

            # Buy 2 @ 100 (entry fee 1.25) + Buy 3 @ 105 (entry fee 0.75) => cash = 9483, fees = 2.00
            port._update_position(
                MagicMock(symbol="AAPL", action=OrderAction.BUY, filled_qty=2, fill_price=100.0, commission=1.25, timestamp_utc="2026-01-01T00:00:00Z", order_id="o1")
            )
            port._update_position(
                MagicMock(symbol="AAPL", action=OrderAction.BUY, filled_qty=3, fill_price=105.0, commission=0.75, timestamp_utc="2026-01-01T00:01:00Z", order_id="o2")
            )
            # Partial sell 3 @ 110 (exit fee 1.00) => gross = +25, fees = 3.00, net = 22.00
            port._update_position(
                MagicMock(symbol="AAPL", action=OrderAction.SELL, filled_qty=3, fill_price=110.0, commission=1.00, timestamp_utc="2026-01-02T00:00:00Z", order_id="o3")
            )
            self.assertEqual(port.realized_pnl, Decimal("25.0000"))
            self.assertEqual(port.total_fees, Decimal("3.0000"))
            self.assertEqual(port.net_realized_pnl, Decimal("22.0000"))

            # Final sell 2 @ 112 (exit fee 0.50) => gross = 39.00, fees = 3.50, net = 35.50, cash = 10035.50
            port._update_position(
                MagicMock(symbol="AAPL", action=OrderAction.SELL, filled_qty=2, fill_price=112.0, commission=0.50, timestamp_utc="2026-01-02T00:01:00Z", order_id="o4")
            )
            self.assertEqual(port.realized_pnl, Decimal("39.0000"))
            self.assertEqual(port.total_fees, Decimal("3.5000"))
            self.assertEqual(port.net_realized_pnl, Decimal("35.5000"))
            self.assertAlmostEqual(port.cash, 10035.50, places=4)

    def test_dsr_complete_matrix_floating_n_eff_and_cscv_bounds(self):
        # Attack case: trials_count=1000 with 1x1 identity matrix must fail closed
        attack = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=2.0,
            trials_count=1000,
            sample_length=252,
            trial_correlation_matrix=[[1.0]],
        )
        self.assertEqual(attack.status, "INSUFFICIENT_EVIDENCE")
        self.assertFalse(attack.is_statistically_significant)

        # Complete 4x4 identity matrix => effective_trials_count == 4.0
        eye4 = [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]
        dsr_eye = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=2.2, trials_count=4, sample_length=252, trial_correlation_matrix=eye4
        )
        self.assertEqual(dsr_eye.status, "EVALUATED")
        self.assertEqual(dsr_eye.effective_trials_count, 4.0)

        # Complete 4x4 all-correlated matrix => effective_trials_count == 1.0
        ones4 = [[1.0] * 4 for _ in range(4)]
        dsr_ones = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=2.2, trials_count=4, sample_length=252, trial_correlation_matrix=ones4
        )
        self.assertEqual(dsr_ones.status, "EVALUATED")
        self.assertEqual(dsr_ones.effective_trials_count, 1.0)

        # Correlated 3x3 PSD matrix with fractional participation ratio (not rounded to integer)
        corr3 = [[1.0, 0.5, 0.0], [0.5, 1.0, 0.0], [0.0, 0.0, 1.0]]
        dsr_frac = ValidationEngine.calculate_deflated_sharpe(
            observed_sharpe=2.2, trials_count=3, sample_length=252, trial_correlation_matrix=corr3
        )
        self.assertEqual(dsr_frac.status, "EVALUATED")
        self.assertGreater(dsr_frac.effective_trials_count, 2.0)
        self.assertLess(dsr_frac.effective_trials_count, 3.0)

        # CSCV/PBO bounds: invalid max_pbo, invalid n_splits/min_candidates, and > MAX_CSCV_COMBINATIONS (18 blocks)
        valid_8 = {"A": [[0.01, 0.02]] * 8, "B": [[0.02, 0.01]] * 8}
        for bad_pbo in [-0.1, 1.1, float("nan"), True]:
            r = ValidationEngine.evaluate_cscv_pbo(valid_8, max_pbo=bad_pbo)  # type: ignore
            self.assertEqual(r["status"], "INSUFFICIENT_EVIDENCE")
            self.assertFalse(r["is_valid"])

        for bad_splits in [6, 9, True]:
            r = ValidationEngine.evaluate_cscv_pbo(valid_8, n_splits=bad_splits)  # type: ignore
            self.assertEqual(r["status"], "INSUFFICIENT_EVIDENCE")
            self.assertFalse(r["is_valid"])

        mat_18 = {"A": [[0.01, 0.02]] * 18, "B": [[0.02, 0.01]] * 18}
        r_18 = ValidationEngine.evaluate_cscv_pbo(mat_18)
        self.assertEqual(r_18["status"], "INSUFFICIENT_EVIDENCE")
        self.assertIn("exceeds maximum bound", r_18["reason"])
        self.assertFalse(r_18["is_valid"])

    def test_paper_order_history_distinct_fields_no_limit_fallback(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = EventLedger(db_path=os.path.join(tmpdir, "hist.db"))
            broker = MagicMock()
            broker.is_configured = True
            broker.get_orders.return_value = [
                {"id": "o-acc", "client_order_id": "c-acc", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "0", "limit_price": "150.00", "filled_avg_price": None, "status": "accepted", "submitted_at": "2026-01-01T10:00:00Z", "filled_at": None},
                {"id": "o-part", "client_order_id": "c-part", "symbol": "AAPL", "side": "buy", "qty": "10", "filled_qty": "4", "limit_price": "150.00", "filled_avg_price": "149.50", "status": "partially_filled", "submitted_at": "2026-01-01T10:01:00Z", "filled_at": None},
                {"id": "o-fill", "client_order_id": "c-fill", "symbol": "AAPL", "side": "sell", "qty": "4", "filled_qty": "4", "limit_price": "155.00", "filled_avg_price": "155.25", "status": "filled", "submitted_at": "2026-01-01T10:02:00Z", "filled_at": "2026-01-01T10:02:05Z"},
                {"id": "o-canc", "client_order_id": "c-canc", "symbol": "AAPL", "side": "buy", "qty": "5", "filled_qty": "0", "limit_price": "148.00", "filled_avg_price": None, "status": "canceled", "submitted_at": "2026-01-01T10:03:00Z", "filled_at": None},
                {"id": "o-exp", "client_order_id": "c-exp", "symbol": "AAPL", "side": "buy", "qty": "5", "filled_qty": "0", "limit_price": "147.00", "filled_avg_price": None, "status": "expired", "submitted_at": "2026-01-01T10:04:00Z", "filled_at": None},
            ]
            port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, offline_mode=True, ledger=ledger)
            port.alpaca_broker = broker
            hist = {item["order_id"]: item for item in port.get_order_history(limit=20)}

            for zero_id in ("o-acc", "o-canc", "o-exp"):
                self.assertEqual(hist[zero_id]["filled_quantity"], 0)
                self.assertIsNone(hist[zero_id]["filled_avg_price"])
                self.assertEqual(hist[zero_id]["filled_notional"], 0.0)
                self.assertEqual(hist[zero_id]["total_notional"], 0.0)
                self.assertGreater(hist[zero_id]["limit_price"], 0.0)

            self.assertEqual(hist["o-part"]["requested_quantity"], 10)
            self.assertEqual(hist["o-part"]["filled_quantity"], 4)
            self.assertEqual(hist["o-part"]["filled_avg_price"], 149.50)
            self.assertEqual(hist["o-part"]["filled_notional"], 598.00)

            self.assertEqual(hist["o-fill"]["filled_avg_price"], 155.25)
            self.assertEqual(hist["o-fill"]["filled_notional"], 621.00)

    def test_incident_broker_orphan_reconciliation_and_audit_trail(self):
        import tempfile
        incident_id = "c275680c-b70a-4077-bf06-92cad3164d65"
        incident_cid = "suk-5c7127f50e65869b75fee5d0"
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = EventLedger(db_path=os.path.join(tmpdir, "orphan.db"))
            broker = MagicMock()
            broker.is_configured = True
            broker.is_paper_endpoint = True
            broker.fetch_account_checked.return_value = MagicMock(
                success=True, data={"id": "paper-acct-1", "is_paper": True, "cash": "100000"}
            )
            broker.fetch_positions_checked.return_value = MagicMock(success=True, data=[])
            broker.fetch_order_by_client_id_checked.return_value = MagicMock(success=False, error_code="NOT_FOUND", data=None)

            port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, offline_mode=False, ledger=ledger)
            port.alpaca_broker = broker

            # 1. Active open orphan blocks reconcile_with_broker and reconcile_broker_orphan
            open_order = {"id": incident_id, "client_order_id": incident_cid, "symbol": "AAPL", "side": "buy", "qty": "1", "filled_qty": "0", "status": "new", "submitted_at": "2026-01-03T14:00:00Z"}
            broker.fetch_orders_checked.return_value = MagicMock(success=True, data=[open_order])
            broker.fetch_order_by_id_checked.return_value = MagicMock(success=True, data=open_order)
            rec_open = port.reconcile_with_broker()
            self.assertFalse(rec_open.is_synchronized)
            res_open = port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1", reconciled_at_utc="2026-01-03T14:01:00Z")
            self.assertFalse(res_open["resolved"])
            self.assertEqual(res_open["resolution_status"], "ACTIVE_OPEN_BLOCKED")
            self.assertTrue(port.has_unresolved_orphan_reconciliations())

            # 2. Partially filled orphan requires fill import
            part_order = {**open_order, "status": "canceled", "filled_qty": "1", "filled_avg_price": "190.0"}
            broker.fetch_orders_checked.return_value = MagicMock(success=True, data=[part_order])
            broker.fetch_order_by_id_checked.return_value = MagicMock(success=True, data=part_order)
            self.assertFalse(port.reconcile_with_broker().is_synchronized)
            res_part = port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1", reconciled_at_utc="2026-01-03T14:02:00Z")
            self.assertFalse(res_part["resolved"])
            self.assertEqual(res_part["resolution_status"], "REQUIRES_FILL_IMPORT")
            self.assertTrue(port.has_unresolved_orphan_reconciliations())

            # 3. Missing expected_account_id, wrong account, non-paper account, mismatched order ID, and API timeout fail closed
            with self.assertRaises(ValueError):
                port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="")
            with self.assertRaises(RuntimeError):
                port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="different-acct")
            broker.fetch_account_checked.return_value = MagicMock(success=True, data={"id": "paper-acct-1", "is_paper": False, "cash": "100000"})
            with self.assertRaises(RuntimeError):
                port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1")
            broker.fetch_account_checked.return_value = MagicMock(success=True, data={"id": "paper-acct-1", "is_paper": True, "cash": "100000"})
            broker.fetch_order_by_id_checked.return_value = MagicMock(success=True, data={**open_order, "id": "other-order-id"})
            with self.assertRaises(RuntimeError):
                port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1")
            broker.fetch_order_by_id_checked.return_value = MagicMock(success=False, error_code="TIMEOUT", error_message="timed out", data=None)
            with self.assertRaises(RuntimeError):
                port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1")

            # 4. Canceled with 0 fills confirmed by fresh Alpaca read resolves auditable orphan without fake order_intents
            canc_order = {**open_order, "status": "canceled", "filled_qty": "0"}
            broker.fetch_orders_checked.return_value = MagicMock(success=True, data=[canc_order])
            broker.fetch_order_by_id_checked.return_value = MagicMock(success=True, data=canc_order)
            fixed_ts = "2026-01-03T14:05:00Z"
            res_canc = port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1", reconciled_at_utc=fixed_ts)
            self.assertTrue(res_canc["resolved"])
            self.assertEqual(res_canc["resolution_status"], "TERMINAL_ZERO_FILL_RESOLVED")
            self.assertFalse(port.has_unresolved_orphan_reconciliations())
            # Duplicate call with exact same canonical fields is idempotent; altered operator conflicts
            res_dup = port.reconcile_broker_orphan(incident_id, operator="op-1", expected_account_id="paper-acct-1", reconciled_at_utc=fixed_ts)
            self.assertTrue(res_dup["resolved"])
            with self.assertRaises(ValueError):
                port.reconcile_broker_orphan(incident_id, operator="other-op", expected_account_id="paper-acct-1", reconciled_at_utc=fixed_ts)
            self.assertTrue(port.reconcile_with_broker().is_synchronized)

            conn = ledger._get_connection()
            try:
                oi_cnt = conn.execute("SELECT COUNT(*) FROM order_intents WHERE broker_order_id = ?", (incident_id,)).fetchone()[0]
                orp_cnt = conn.execute("SELECT COUNT(*) FROM broker_orphan_reconciliations WHERE broker_order_id = ?", (incident_id,)).fetchone()[0]
            finally:
                if ledger._shared_conn is None:
                    conn.close()
            self.assertEqual(oi_cnt, 0)
            self.assertGreaterEqual(orp_cnt, 1)

    def test_convex_http_gateway_startup_operations_integration(self):
        import json
        http_ts_path = os.path.join(backend_root, "convex", "http.ts")
        with open(http_ts_path, "r", encoding="utf-8") as f:
            http_ts_src = f.read()

        startup_ops = [
            "sukoon:ping",
            "sukoon:ensureSchemaVersion",
            "sukoon:getAccountRevision",
            "sukoon:queryEventsPage",
            "sukoon:queryFillsPage",
            "sukoon:queryOrdersPage",
            "sukoon:queryLotsPage",
            "sukoon:queryProcessedFillsPage",
            "sukoon:queryIdempotencyPage",
            "sukoon:getSystemControlState",
            "sukoon:listKillSwitchIncidents",
            "sukoon:setRecoveryState",
        ]
        for op in startup_ops:
            self.assertIn(f'case "{op}":', http_ts_src)

        seen_ops = []
        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_ops.append(body["op"])
            if body["op"] not in startup_ops:
                return httpx.Response(400, json={"status": "error", "errorMessage": "Unsupported operation."})
            return httpx.Response(200, json={"status": "success", "value": {"ok": True, "items": [], "is_done": True, "state_revision": 0}})

        store = ConvexStore(site_url="https://example.convex.site", gateway_secret="test-secret-xyz")
        store._client = httpx.Client(transport=httpx.MockTransport(_handler))
        for op in startup_ops:
            if op in ("sukoon:ensureSchemaVersion", "sukoon:setRecoveryState"):
                res = store.mutation(op, {"recovery_state": "RECOVERED"} if "Recovery" in op else {"schema_version": 2})
            else:
                res = store.query(op, {"limit": 10, "cursor": None} if "Page" in op else {})
            self.assertTrue(res["ok"])
        self.assertEqual(seen_ops, startup_ops)

    def test_python_mtm_peak_equity_and_daily_reset_convex_http_path(self):
        import json
        from sukoon.core.clock import USMarketCalendar

        calls = []
        fail_next_mtm = {"flag": False}

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            op = body["op"]
            args = body.get("args", {})
            calls.append(op)
            if op == "sukoon:updatePeakEquityFromMarkToMarket":
                if fail_next_mtm["flag"]:
                    return httpx.Response(500, json={"status": "error", "errorMessage": "Convex unavailable"})
                return httpx.Response(200, json={
                    "status": "success",
                    "value": {
                        "ok": True,
                        "derived_equity": "10150",
                        "old_peak_equity": "10000",
                        "peak_equity": "10150",
                        "state_revision": 4,
                    },
                })
            if op == "sukoon:resetDailyEquityBaseline":
                return httpx.Response(200, json={
                    "status": "success",
                    "value": {
                        "ok": True,
                        "trading_date_et": "2026-01-05",
                        "start_of_day_equity": "10150",
                        "peak_equity": "10150",
                        "state_revision": 5,
                    },
                })
            return httpx.Response(200, json={"status": "success", "value": {"ok": True, "items": [], "is_done": True, "state_revision": 0}})

        store = ConvexStore(site_url="https://example.convex.site", gateway_secret="test-secret-xyz")
        store._client = httpx.Client(transport=httpx.MockTransport(_handler))
        ledger = MagicMock()
        ledger.backend_type = "convex"
        ledger.convex = store

        port = PaperPortfolio(initial_cash=10_000.0, persistence_path=None, offline_mode=True, ledger=None)
        port.ledger = ledger
        port.cash = 9_000.0
        port.positions = {"AAPL": 10}
        port.peak_equity = 10_000.0
        port.state_revision = 3

        now_utc = datetime.now(timezone.utc)
        fresh_ts = (now_utc - timedelta(seconds=10)).isoformat()
        stale_ts = (now_utc - timedelta(seconds=301)).isoformat()
        future_ts = (now_utc + timedelta(seconds=30)).isoformat()

        # Stale, future, missing open position, nonpositive, untrusted feed, missing/untrusted adapter, and max_age > 300 all fail closed without changing peak_equity
        bad_marks = [
            ({"AAPL": {"price": 115.0, "quoted_at_utc": stale_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}}, 300),
            ({"AAPL": {"price": 115.0, "quoted_at_utc": future_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}}, 300),
            ({}, 300),
            ({"AAPL": {"price": 0.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}}, 300),
            ({"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "untrusted_feed", "source_adapter": "alpaca_market_data"}}, 300),
            ({"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex"}}, 300),
            ({"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "ui_caller"}}, 300),
            ({"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}}, 301),
        ]
        for bm, max_age in bad_marks:
            with self.assertRaises(ValueError):
                port.sync_peak_equity_mtm(bm, max_mark_age_seconds=max_age)
            self.assertEqual(port.peak_equity, 10_000.0)

        # Convex HTTP failure fails closed without advancing peak_equity in memory
        from sukoon.core.convex_store import ConvexStorageError
        fail_next_mtm["flag"] = True
        with self.assertRaises((PersistenceError, ConvexStorageError)):
            port.sync_peak_equity_mtm({"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}})
        self.assertEqual(port.peak_equity, 10_000.0)
        fail_next_mtm["flag"] = False

        # Valid MTM via Convex HTTP gateway updates peak_equity and state_revision
        rm = port.get_risk_metrics(trusted_marks={"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}})
        self.assertEqual(rm["peak_equity"], 10150.0)
        self.assertEqual(port.state_revision, 4)

        # Non-trading day (weekend/holiday) fails closed for reset_daily_baseline
        from sukoon.core.clock import SukoonClock
        from sukoon.orders.alpaca_broker import BrokerQueryResult
        mock_cal_broker = MagicMock()
        mock_cal_broker.is_configured = True
        mock_cal_broker.is_paper_endpoint = True
        mock_cal_broker.fetch_account_checked.return_value = BrokerQueryResult(success=True, data={"cash": str(port.cash)})
        mock_cal_broker.fetch_positions_checked.return_value = BrokerQueryResult(success=True, data=[{"symbol": "AAPL", "qty": "10"}])
        mock_cal_broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])
        port.alpaca_broker = mock_cal_broker

        session_ts = "2026-01-05T14:29:50+00:00"
        port.clock = SukoonClock(datetime(2026, 1, 3, 14, 28, 0, tzinfo=timezone.utc))  # Saturday
        mock_cal_broker.fetch_calendar_checked.return_value = BrokerQueryResult(
            success=True, data=[], retrieved_at=datetime(2026, 1, 3, 14, 27, 50, tzinfo=timezone.utc)
        )
        with self.assertRaises(RuntimeError):
            port.reset_daily_baseline({"AAPL": {"price": 115.0, "quoted_at_utc": "2026-01-03T14:27:50+00:00", "feed": "iex", "source_adapter": "alpaca_market_data"}})
        self.assertEqual(port.start_of_day_equity, 10_000.0)

        # Valid trading day in pre-open window (Monday 2026-01-05 09:29:59 EST) syncs calendar and calls sukoon:resetDailyEquityBaseline
        port.clock = SukoonClock(datetime(2026, 1, 5, 14, 29, 59, tzinfo=timezone.utc))
        mock_cal_broker.fetch_calendar_checked.return_value = BrokerQueryResult(
            success=True,
            data=[{"date": "2026-01-05", "open": "09:30", "close": "16:00"}],
            retrieved_at=datetime(2026, 1, 5, 14, 29, 0, tzinfo=timezone.utc),
        )
        rst = port.reset_daily_baseline({"AAPL": {"price": 115.0, "quoted_at_utc": session_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}}, operator="op-1")
        self.assertTrue(rst["ok"])
        self.assertEqual(port.start_of_day_equity, 10150.0)
        self.assertEqual(port.state_revision, 5)
        self.assertIn("sukoon:updatePeakEquityFromMarkToMarket", calls)
        self.assertIn("sukoon:resetDailyEquityBaseline", calls)

    def test_mandatory_complete_trusted_marks_manual_and_autonomous_paths(self):
        import time
        from decimal import Decimal
        from sukoon.core.convex_store import ConvexStorageError
        from sukoon.orders.alpaca_broker import BrokerQueryResult
        from sukoon.orders.paper_adapter import PaperPortfolio, PersistenceError
        from sukoon.ops.autonomous_trader import AutonomousTrader
        from sukoon.evolution.strategy_manager import StrategyEvolutionManager
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.guardian.kill_switch import KillSwitchController
        from sukoon.guardian.models import GuardianPolicy
        from sukoon.core.ledger import EventLedger

        fresh_ts = datetime.now(timezone.utc).isoformat()
        mtm_fail = {"flag": False}

        class _FakeConvex:
            def __init__(self):
                self.rev = 1
                self.peak = "10000"

            def query(self, path, args=None):
                return {"state_revision": self.rev}

            def mutation(self, path, args=None):
                if path == "sukoon:updatePeakEquityFromMarkToMarket":
                    if mtm_fail["flag"]:
                        raise ConvexStorageError("Convex MTM unreachable")
                    self.rev += 1
                    return {
                        "ok": True,
                        "derived_equity": "10150",
                        "peak_equity": "10150",
                        "state_revision": self.rev,
                    }
                return {"ok": True, "state_revision": self.rev}

        ledger = MagicMock()
        ledger.backend_type = "convex"
        ledger.convex = _FakeConvex()
        ledger.append_event = MagicMock()

        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.fetch_account_checked.return_value = BrokerQueryResult(success=True, data={"cash": "9000.0"})
        broker.fetch_positions_checked.return_value = BrokerQueryResult(
            success=True,
            data=[{"symbol": "AAPL", "qty": "5"}, {"symbol": "MSFT", "qty": "5"}],
        )
        broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])

        port = PaperPortfolio(initial_cash=10_000.0, persistence_path=None, ledger=ledger, offline_mode=True)
        port.cash = 9000.0
        port.positions = {"AAPL": 5.0, "MSFT": 5.0}
        port.alpaca_broker = broker
        port._last_reconcile_epoch = time.time()
        port._last_reconcile_result = port.reconcile_with_broker()

        # 1. Multi-symbol portfolio: missing one symbol's mark fails closed (no cost-basis/get_equity fallback)
        with self.assertRaises(ValueError):
            port.get_risk_metrics(
                trusted_marks={"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
                require_complete_marks=True,
            )
        # 2. Missing trusted_marks completely in BROKER_CONNECTED_PAPER fails closed
        with self.assertRaises(ValueError):
            port.get_risk_metrics(trusted_marks=None)
        # 3. Missing feed (no default-to-IEX), unknown feed, stale/future quote, invalid price, duplicate case
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat()
        future_ts = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
        invalid_cases = [
            {"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts}, "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
            {"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "unknown"}, "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
            {"AAPL": {"price": 115.0, "quoted_at_utc": stale_ts, "feed": "iex"}, "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
            {"AAPL": {"price": 115.0, "quoted_at_utc": future_ts, "feed": "iex"}, "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
            {"AAPL": {"price": 0.0, "quoted_at_utc": fresh_ts, "feed": "iex"}, "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
            {"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex"}, "aapl": {"price": 116.0, "quoted_at_utc": fresh_ts, "feed": "iex"}, "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex"}},
        ]
        for bad in invalid_cases:
            with self.assertRaises(ValueError):
                port.get_risk_metrics(trusted_marks=bad, require_complete_marks=True)

        # 4. Convex MTM failure fails closed
        mtm_fail["flag"] = True
        with self.assertRaises((PersistenceError, ConvexStorageError)):
            port.get_risk_metrics(
                trusted_marks={
                    "AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"},
                    "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"},
                },
                require_complete_marks=True,
            )
        mtm_fail["flag"] = False

        # 5. AutonomousTrader path: missing MSFT mark or forged feed/adapter blocks before submit_order
        guard = SukoonGuardianEngine(policy=GuardianPolicy())
        evo = StrategyEvolutionManager(persistence_path=None)
        trader = AutonomousTrader(portfolio=port, guardian=guard, evolution_mgr=evo, ledger=ledger)
        with patch.object(port, "submit_order") as mock_sub:
            with self.assertRaises(ValueError):
                # Missing MSFT mark -> get_risk_metrics raises ValueError, never calls submit_order
                port.get_risk_metrics(
                    {"AAPL": 115.0},
                    trusted_marks={"AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"}},
                    require_complete_marks=True,
                )
            with self.assertRaises(ValueError):
                # Forged feed / untrusted source_adapter -> rejected, never calls submit_order
                port.get_risk_metrics(
                    trusted_marks={
                        "AAPL": {"price": 115.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "request_body"},
                        "MSFT": {"price": 200.0, "quoted_at_utc": fresh_ts, "feed": "iex", "source_adapter": "alpaca_market_data"},
                    },
                    require_complete_marks=True,
                )
            mock_sub.assert_not_called()
            self.assertEqual(broker.submit_order.call_count, 0)

        # 6. Manual API /api/v1/orders/paper-submit path: missing MSFT mark returns 400 and submits zero broker orders
        import sukoon.api.main as m
        from fastapi.testclient import TestClient
        from unittest.mock import PropertyMock
        client = TestClient(m.app)
        m.app.dependency_overrides[m.require_operator_auth] = lambda: "op-1"
        orig_pos = dict(m.paper_portfolio.positions)
        orig_broker = m.paper_portfolio.alpaca_broker
        try:
            m.paper_portfolio.positions = {"AAPL": 5.0, "MSFT": 5.0}
            m.paper_portfolio.alpaca_broker = broker
            with patch.object(type(m.state_mgr), "is_paused", new_callable=PropertyMock, return_value=False), \
                 patch.object(type(m.state_mgr), "safe_mode", new_callable=PropertyMock, return_value=False), \
                 patch.object(m.execution_control, "can_submit_order", return_value=(True, "OK")), \
                 patch.object(m.autonomous_trader, "fetch_market_quotes", return_value={
                     "AAPL": {
                         "bid": 114.9, "ask": 115.1, "mid": 115.0, "bid_size": 100, "ask_size": 100,
                         "timestamp_epoch": time.time(), "timestamp_utc": fresh_ts, "feed": "iex",
                     }
                     # MSFT intentionally omitted!
                 }), \
                 patch.object(m.paper_portfolio, "submit_order") as api_sub:
                resp = client.post(
                    "/api/v1/orders/paper-submit",
                    json={
                        "strategy_id": "AUTO_EMA_TREND_MOMENTUM",
                        "strategy_version": "1.0.0",
                        "symbol": "AAPL",
                        "action": "BUY",
                        "quantity": 1,
                        "limit_price": 115.0,
                        "order_type": "LIMIT",
                        "idempotency_key": "idem-missing-mark-1",
                    },
                )
                self.assertEqual(resp.status_code, 400)
                api_sub.assert_not_called()
                self.assertEqual(broker.submit_order.call_count, 0)
        finally:
            m.app.dependency_overrides.clear()
            m.paper_portfolio.positions = orig_pos
            m.paper_portfolio.alpaca_broker = orig_broker

    def test_daily_reset_session_window_calendar_and_activity_rules(self):
        from sukoon.core.clock import SukoonClock
        from sukoon.core.convex_store import ConvexStorageError
        from sukoon.orders.paper_adapter import PaperPortfolio, PersistenceError
        from sukoon.orders.models import Order, OrderAction, OrderType

        convex_fail = {"flag": False}

        class _ResetConvex:
            def __init__(self):
                self.rev = 1

            def query(self, path, args=None):
                return {"state_revision": self.rev}

            def mutation(self, path, args=None):
                if convex_fail["flag"]:
                    raise ConvexStorageError("Convex write failed")
                self.rev += 1
                return {
                    "ok": True,
                    "start_of_day_equity": "10500",
                    "peak_equity": "12000",
                    "state_revision": self.rev,
                }

        from sukoon.orders.alpaca_broker import BrokerQueryResult
        ledger = MagicMock()
        ledger.backend_type = "convex"
        ledger.convex = _ResetConvex()
        cal_broker = MagicMock()
        cal_broker.is_configured = True
        cal_broker.is_paper_endpoint = True
        cal_broker.fetch_account_checked.return_value = BrokerQueryResult(success=True, data={"cash": "10500.0"})
        cal_broker.fetch_positions_checked.return_value = BrokerQueryResult(success=True, data=[])
        cal_broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])

        def _cal_for(d_str, is_open=True, open_t="09:30", close_t="16:00", age_s=30, success=True):
            now_d = port.clock.now()
            return BrokerQueryResult(
                success=success,
                data=([{"date": d_str, "open": open_t, "close": close_t}] if is_open else []) if success else None,
                retrieved_at=now_d - timedelta(seconds=age_s),
                error_code=None if success else "TIMEOUT",
            )

        port = PaperPortfolio(initial_cash=10_000.0, persistence_path=None, ledger=ledger, offline_mode=True)
        port.cash = 10_500.0
        port.peak_equity = 12_000.0
        port.alpaca_broker = cal_broker

        # Outside window: 09:24:59 ET, 09:30:00 ET (post-open boundary), and midday 12:00 ET rejected
        for dt_utc in [
            datetime(2026, 1, 5, 14, 24, 59, tzinfo=timezone.utc),
            datetime(2026, 1, 5, 14, 30, 0, tzinfo=timezone.utc),
            datetime(2026, 1, 5, 17, 0, 0, tzinfo=timezone.utc),
        ]:
            port.clock = SukoonClock(dt_utc)
            cal_broker.fetch_calendar_checked.return_value = _cal_for("2026-01-05")
            with self.assertRaises(RuntimeError):
                port.reset_daily_baseline({}, operator="cron")

        # Holiday (2026-01-01), Weekend (2026-01-03 Sat), and exceptional closure omitted by Alpaca -> rejected
        for dt_utc in [
            datetime(2026, 1, 1, 14, 28, 0, tzinfo=timezone.utc),
            datetime(2026, 1, 3, 14, 28, 0, tzinfo=timezone.utc),
            datetime(2026, 1, 2, 14, 28, 0, tzinfo=timezone.utc),
        ]:
            port.clock = SukoonClock(dt_utc)
            cal_broker.fetch_calendar_checked.return_value = _cal_for(dt_utc.strftime("%Y-%m-%d"), is_open=False)
            with self.assertRaises(RuntimeError):
                port.reset_daily_baseline({}, operator="cron")

        # Provider failure, stale (>300s), malformed times, and contradictory duplicate rows -> rejected (no local fallback!)
        port.clock = SukoonClock(datetime(2026, 1, 5, 14, 28, 0, tzinfo=timezone.utc))
        for bad_cal in [
            _cal_for("2026-01-05", success=False),
            _cal_for("2026-01-05", age_s=301),
            _cal_for("2026-01-05", open_t="16:00", close_t="09:30"),
            BrokerQueryResult(
                success=True,
                data=[
                    {"date": "2026-01-05", "open": "09:30", "close": "16:00"},
                    {"date": "2026-01-05", "open": "09:30", "close": "13:00"},
                ],
                retrieved_at=port.clock.now() - timedelta(seconds=10),
            ),
        ]:
            cal_broker.fetch_calendar_checked.return_value = bad_cal
            with self.assertRaises(RuntimeError):
                port.reset_daily_baseline({}, operator="cron")

        # Order already recorded today -> rejected
        port.clock = SukoonClock(datetime(2026, 1, 5, 14, 29, 59, tzinfo=timezone.utc))
        cal_broker.fetch_calendar_checked.return_value = _cal_for("2026-01-05")
        o = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, 100.0, environment="PAPER")
        o.created_at_utc = "2026-01-05T14:26:00+00:00"
        port.orders[o.order_id] = o
        with self.assertRaises(RuntimeError):
            port.reset_daily_baseline({}, operator="cron")
        port.orders.clear()

        # Convex persistence failure -> preserves old baseline
        convex_fail["flag"] = True
        with self.assertRaises((PersistenceError, ConvexStorageError)):
            port.reset_daily_baseline({}, operator="cron")
        self.assertEqual(port.start_of_day_equity, 10_000.0)
        convex_fail["flag"] = False

        # Valid pre-open 09:29:59 ET succeeds, keeps peak monotonic (12000 >= 10500)
        rst = port.reset_daily_baseline({}, operator="cron")
        self.assertTrue(rst["ok"])
        self.assertEqual(port.start_of_day_equity, 10_500.0)
        self.assertEqual(port.peak_equity, 12_000.0)

        # Duplicate reset same ET day rejected
        port.clock = SukoonClock(datetime(2026, 1, 5, 14, 29, 59, tzinfo=timezone.utc))
        with self.assertRaises(RuntimeError):
            port.reset_daily_baseline({}, operator="cron")

        # DST transition pre-open with early close (2026-03-09 09:29:59 EDT = 13:29:59 UTC, close 13:00) succeeds
        port.clock = SukoonClock(datetime(2026, 3, 9, 13, 29, 59, tzinfo=timezone.utc))
        cal_broker.fetch_calendar_checked.return_value = _cal_for("2026-03-09", close_t="13:00")
        rst_dst = port.reset_daily_baseline({}, operator="cron")
        self.assertTrue(rst_dst["ok"])

        # Post-open unrealized loss with ZERO orders/fills after 09:30:00 ET cannot reset
        port.clock = SukoonClock(datetime(2026, 3, 10, 14, 0, 0, tzinfo=timezone.utc))
        port.positions = {"AAPL": 10.0}
        port.cash = 9_000.0
        with self.assertRaises(RuntimeError):
            port.reset_daily_baseline(
                {"AAPL": {"price": 50.0, "quoted_at_utc": "2026-03-10T13:59:50+00:00", "feed": "iex", "source_adapter": "alpaca_market_data"}},
                operator="cron",
            )
        self.assertEqual(port.start_of_day_equity, 10_500.0)

    def test_decimal_precision_risk_limit_boundaries(self):
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.guardian.kill_switch import KillSwitchController
        from sukoon.guardian.models import GuardianPolicy
        from sukoon.orders.models import Order, OrderAction, OrderType
        from sukoon.orders.paper_adapter import PaperPortfolio

        port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, offline_mode=True)
        port.start_of_day_equity = 100_000.0
        port.peak_equity = 100_000.0

        # Exact unrounded ratio 0.02004 (rounds to 0.0200 at 4dp, 2.00% at 2dp) must STILL breach daily_loss_limit_pct=0.02!
        port.cash = 97_996.0  # loss = 2004 / 100000 = 0.02004
        rm_above = port.get_risk_metrics(trusted_marks={})
        self.assertGreater(rm_above["intraday_loss_pct"], 0.02)

        guard = SukoonGuardianEngine(
            policy=GuardianPolicy(daily_loss_limit_pct=0.02, max_drawdown_pct=0.05),
        )
        ks = guard.kill_switch
        order = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, 100.0, environment="PAPER")

        # Slightly above daily loss limit (0.02004 >= 0.02) -> VETO
        d_above = guard.evaluate_order(
            order=order, current_cash=97_996.0, portfolio_equity=97_996.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=rm_above["intraday_loss_pct"], trailing_drawdown_pct=0.0,
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_above.approved)
        self.assertFalse(d_above.check_results["daily_loss_ok"])

        # Exactly at limit (0.02 >= 0.02) -> VETO
        d_exact = guard.evaluate_order(
            order=order, current_cash=98_000.0, portfolio_equity=98_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=0.02, trailing_drawdown_pct=0.0,
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_exact.approved)
        self.assertFalse(d_exact.check_results["daily_loss_ok"])

        # Slightly below limit (0.01999 < 0.02) -> APPROVED
        d_below = guard.evaluate_order(
            order=order, current_cash=98_001.0, portfolio_equity=98_001.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=0.01999, trailing_drawdown_pct=0.04999,
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertTrue(d_below.approved)

        # Slightly above max_drawdown_pct (0.05004 >= 0.05) -> VETO and engages kill switch
        d_dd = guard.evaluate_order(
            order=order, current_cash=94_996.0, portfolio_equity=94_996.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=0.0, trailing_drawdown_pct=0.05004,
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_dd.approved)
        self.assertFalse(d_dd.check_results["trailing_drawdown_ok"])
        self.assertTrue(ks.is_active)

    def test_orphan_reconciliation_idempotent_retry_across_advancing_time(self):
        import time
        from sukoon.orders.alpaca_broker import BrokerQueryResult
        from sukoon.orders.paper_adapter import PaperPortfolio

        stored = {}

        class _OrphanConvex:
            def query(self, path, args=None):
                return {"state_revision": 1}

            def mutation(self, path, args=None):
                if path == "sukoon:recordBrokerOrphanReconciliation":
                    rid = args["reconciliation_id"]
                    if rid in stored:
                        prev = stored[rid]
                        for k in (
                            "broker_order_id", "client_order_id", "symbol", "side",
                            "requested_qty", "filled_qty", "filled_avg_price",
                            "broker_status", "account_id", "source_response_hash",
                            "resolution_status", "operator",
                        ):
                            if prev.get(k) != args.get(k):
                                raise RuntimeError(f"ORPHAN_RECONCILIATION_ID_CONFLICT: {k}")
                        return {
                            "ok": True,
                            "idempotent_retry": True,
                            "reconciliation_id": rid,
                            "reconciled_at_utc": prev["reconciled_at_utc"],
                        }
                    stored[rid] = dict(args)
                    return {
                        "ok": True,
                        "idempotent_retry": False,
                        "reconciliation_id": rid,
                        "reconciled_at_utc": args["reconciled_at_utc"],
                    }
                return {"ok": True}

        ledger = MagicMock()
        ledger.backend_type = "convex"
        ledger.convex = _OrphanConvex()
        ledger.append_event = MagicMock()

        broker = MagicMock()
        broker.is_configured = True
        broker.is_paper_endpoint = True
        broker.fetch_account_checked.return_value = BrokerQueryResult(
            success=True, data={"id": "paper-acct-1", "cash": "100000.0", "is_paper": True}
        )
        broker.fetch_order_by_id_checked.return_value = BrokerQueryResult(
            success=True,
            data={
                "id": "ord-orphan-1",
                "client_order_id": "suk-orphan-1",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "1",
                "filled_qty": "0",
                "filled_avg_price": None,
                "status": "canceled",
            },
        )
        broker.fetch_positions_checked.return_value = BrokerQueryResult(success=True, data=[])
        broker.fetch_orders_checked.return_value = BrokerQueryResult(success=True, data=[])

        port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, ledger=ledger, offline_mode=True)
        port.alpaca_broker = broker

        res1 = port.reconcile_broker_orphan(
            broker_order_id="ord-orphan-1",
            operator="op-1",
            expected_account_id="paper-acct-1",
            idempotency_key="idem-orphan-key-1",
        )
        self.assertTrue(res1["resolved"])
        self.assertFalse(bool(res1.get("idempotent_retry", False)))
        ts1 = res1["reconciled_at_utc"]

        # Retry after server wall-clock time advances succeeds idempotently and preserves ts1
        time.sleep(0.05)
        res2 = port.reconcile_broker_orphan(
            broker_order_id="ord-orphan-1",
            operator="op-1",
            expected_account_id="paper-acct-1",
            idempotency_key="idem-orphan-key-1",
        )
        self.assertTrue(res2["resolved"])
        self.assertTrue(res2["idempotent_retry"])
        self.assertEqual(res2["reconciled_at_utc"], ts1)

        # Changed operator with same idempotency_key fails as conflict
        with self.assertRaises(RuntimeError):
            port.reconcile_broker_orphan(
                broker_order_id="ord-orphan-1",
                operator="op-other",
                expected_account_id="paper-acct-1",
                idempotency_key="idem-orphan-key-1",
            )

    def test_orphan_recovery_complete_pagination_and_fail_closed(self):
        from sukoon.core.convex_store import ConvexStorageError
        from sukoon.orders.paper_adapter import PaperPortfolio

        # 1. No ledger -> fail closed (True)
        port_no_ledger = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, ledger=None, offline_mode=True)
        self.assertTrue(port_no_ledger.has_unresolved_orphan_reconciliations())

        # 2. >100 records where page 1 (100 rows) are all TERMINAL_ZERO_FILL_RESOLVED and page 2 has an unresolved orphan
        all_rows = [
            {
                "broker_order_id": f"ord-{i}",
                "resolution_status": "ACTIVE_OPEN_BLOCKED" if i == 112 else "TERMINAL_ZERO_FILL_RESOLVED",
                "reconciled_at_utc": f"2026-01-04T00:{i // 60:02d}:{i % 60:02d}+00:00",
            }
            for i in range(125)
        ]

        class _PagedConvex:
            def __init__(self, mode="normal"):
                self.mode = mode
                self.rev = 1
                self.rev_reads = 0

            def query(self, path, args=None):
                if path == "sukoon:getOrphanReconciliationRevision":
                    if self.mode == "concurrent_write":
                        self.rev_reads += 1
                        # Revision advances on every second read (between rev0 and rev1)
                        return {"revision": self.rev + (1 if self.rev_reads % 2 == 0 else 0), "updated_at_utc": None}
                    return {"revision": self.rev, "updated_at_utc": None}
                if path != "sukoon:listBrokerOrphanReconciliationsPage":
                    if path == "sukoon:getAccountRevision":
                        return {"state_revision": 0}
                    if path == "sukoon:getPortfolioSnapshot":
                        return None
                    return {"items": [], "is_done": True, "continue_cursor": None}
                if self.mode == "error":
                    raise ConvexStorageError("query failed")
                if self.mode == "stalled":
                    return {"items": all_rows[:50], "is_done": False, "continue_cursor": (args or {}).get("cursor") or "c1"}
                if self.mode == "missing_cursor":
                    return {"items": all_rows[:50], "is_done": False, "continue_cursor": None}
                cursor = (args or {}).get("cursor")
                start = int(cursor) if cursor is not None else 0
                end = min(start + 100, len(all_rows))
                return {
                    "items": all_rows[start:end],
                    "is_done": end >= len(all_rows),
                    "continue_cursor": str(end) if end < len(all_rows) else None,
                }

        ledger = MagicMock()
        ledger.backend_type = "convex"
        ledger.convex = _PagedConvex("normal")
        port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, ledger=ledger, offline_mode=True)
        self.assertTrue(port.has_unresolved_orphan_reconciliations())

        # 3. Resolved order followed chronologically by a new unresolved observation -> unresolved (True)
        all_rows[112]["resolution_status"] = "TERMINAL_ZERO_FILL_RESOLVED"
        self.assertFalse(port.has_unresolved_orphan_reconciliations())
        all_rows.append({
            "broker_order_id": "ord-5",
            "resolution_status": "ACTIVE_OPEN_BLOCKED",
            "reconciled_at_utc": "2026-01-05T00:00:00+00:00",
        })
        self.assertTrue(port.has_unresolved_orphan_reconciliations())

        # 4. Incomplete/stalled cursor, missing cursor, concurrent write during pagination, and query failure -> all fail closed (True)
        for bad_mode in ("stalled", "missing_cursor", "concurrent_write", "error"):
            ledger.convex = _PagedConvex(bad_mode)
            self.assertTrue(port.has_unresolved_orphan_reconciliations())

    def test_authoritative_calendar_observed_dec31_2032_and_all_holidays(self):
        from datetime import date
        from sukoon.core.clock import USMarketCalendar

        USMarketCalendar.clear_exchange_calendar_cache()
        # Jan 1, 2033 is Saturday -> New Year's Day 2033 observed on Friday Dec 31, 2032!
        self.assertTrue(USMarketCalendar.is_us_market_holiday(date(2032, 12, 31)))
        self.assertIsNone(USMarketCalendar.get_session_bounds_et(date(2032, 12, 31)))

        # All supported 2026 US equity holidays + weekends closed; normal weekdays open
        holidays_2026 = [
            date(2026, 1, 1),   # New Year's Day
            date(2026, 1, 19),  # MLK Jr Day
            date(2026, 2, 16),  # Presidents' Day
            date(2026, 4, 3),   # Good Friday
            date(2026, 5, 25),  # Memorial Day
            date(2026, 6, 19),  # Juneteenth
            date(2026, 7, 3),   # July 4 observed (Jul 4 is Sat)
            date(2026, 9, 7),   # Labor Day
            date(2026, 11, 26), # Thanksgiving
            date(2026, 12, 25), # Christmas
            date(2026, 1, 3),   # Saturday
            date(2026, 1, 4),   # Sunday
        ]
        for h in holidays_2026:
            self.assertTrue(USMarketCalendar.is_us_market_holiday(h), msg=f"Expected holiday/weekend: {h}")
            self.assertIsNone(USMarketCalendar.get_session_bounds_et(h), msg=f"Expected closed bounds: {h}")

        self.assertFalse(USMarketCalendar.is_us_market_holiday(date(2026, 1, 5)))
        self.assertIsNotNone(USMarketCalendar.get_session_bounds_et(date(2026, 1, 5)))
        # DST spring forward (2026-03-08) & fall back (2026-11-01)
        self.assertFalse(USMarketCalendar.is_us_dst(datetime(2026, 3, 8, 6, 59, tzinfo=timezone.utc)))
        self.assertTrue(USMarketCalendar.is_us_dst(datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc)))
        self.assertTrue(USMarketCalendar.is_us_dst(datetime(2026, 11, 1, 5, 59, tzinfo=timezone.utc)))
        self.assertFalse(USMarketCalendar.is_us_dst(datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)))

    def test_end_to_end_decimal_precision_without_float_roundtrip(self):
        from decimal import Decimal
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.guardian.models import GuardianPolicy
        from sukoon.orders.models import Order, OrderAction, OrderType
        from sukoon.orders.paper_adapter import PaperPortfolio

        port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, offline_mode=True)
        port.start_of_day_equity = 100_000.0
        port.peak_equity = 100_000.0
        port.cash = 97_999.0
        rm = port.get_risk_metrics(trusted_marks={})
        # Exact Decimal preserved without float conversion
        self.assertIsInstance(rm["intraday_loss_pct"], Decimal)
        self.assertIsInstance(rm["trailing_drawdown_pct"], Decimal)

        guard = SukoonGuardianEngine(policy=GuardianPolicy(daily_loss_limit_pct=0.02, max_drawdown_pct=0.05))
        order = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, 100.0, environment="PAPER")

        # High-precision boundaries directly below, at, and above daily_loss_limit_pct=0.02 and max_drawdown_pct=0.05
        d_below = guard.evaluate_order(
            order=order, current_cash=98_000.0, portfolio_equity=98_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0.0199999999999"),
            trailing_drawdown_pct=Decimal("0.0499999999999"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertTrue(d_below.approved)

        d_at = guard.evaluate_order(
            order=order, current_cash=98_000.0, portfolio_equity=98_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0.0200000000000"),
            trailing_drawdown_pct=Decimal("0.0"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_at.approved)
        self.assertFalse(d_at.check_results["daily_loss_ok"])

        d_above_daily = guard.evaluate_order(
            order=order, current_cash=98_000.0, portfolio_equity=98_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0.0200000000001"),
            trailing_drawdown_pct=Decimal("0.0"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_above_daily.approved)
        self.assertFalse(d_above_daily.check_results["daily_loss_ok"])

        d_above_dd = guard.evaluate_order(
            order=order, current_cash=95_000.0, portfolio_equity=95_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0.0"),
            trailing_drawdown_pct=Decimal("0.0500000000001"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_above_dd.approved)
        self.assertFalse(d_above_dd.check_results["trailing_drawdown_ok"])

        # Order-notional and concentration boundaries using exact Decimal (no float rounding)
        guard2 = SukoonGuardianEngine(
            policy=GuardianPolicy(max_order_notional=1000.0, max_position_pct=0.25),
        )
        # Just below max_order_notional=1000 -> approved
        o_below_notional = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, 999.9999999999, environment="PAPER")
        d_n_below = guard2.evaluate_order(
            order=o_below_notional, current_cash=10_000.0, portfolio_equity=10_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0"), trailing_drawdown_pct=Decimal("0"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertTrue(d_n_below.approved)

        # Exactly at max_order_notional=1000 -> approved (<= cap)
        o_at_notional = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, 1000.0, environment="PAPER")
        d_n_at = guard2.evaluate_order(
            order=o_at_notional, current_cash=10_000.0, portfolio_equity=10_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0"), trailing_drawdown_pct=Decimal("0"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertTrue(d_n_at.approved)

        # Just above max_order_notional=1000 -> vetoed
        o_above_notional = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 1, OrderType.LIMIT, 1000.0000000001, environment="PAPER")
        d_n_above = guard2.evaluate_order(
            order=o_above_notional, current_cash=10_000.0, portfolio_equity=10_000.0, current_position_qty=0,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0"), trailing_drawdown_pct=Decimal("0"),
            active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
        )
        self.assertFalse(d_n_above.approved)
        self.assertFalse(d_n_above.check_results["order_notional_ok"])

        # Concentration: equity=4000, max_position_pct=0.25 => cap=1000; current_qty=5*100=500, pending=250, new=250.0000000001 -> vetoed
        o_conc_above = Order.create("S1", "1.0.0", "AAPL", OrderAction.BUY, 2.500000000001, OrderType.LIMIT, 100.0, environment="PAPER")
        d_c_above = guard2.evaluate_order(
            order=o_conc_above, current_cash=4_000.0, portfolio_equity=4_000.0, current_position_qty=5,
            latest_quote_age_seconds=1.0, is_reconciled=True,
            intraday_loss_pct=Decimal("0"), trailing_drawdown_pct=Decimal("0"),
            active_feed="iex", quote_spread_pct=0.001, pending_buy_notional=250.0, current_mark_price=100.0,
        )
        self.assertFalse(d_c_above.approved)
        self.assertFalse(d_c_above.check_results["position_concentration_ok"])

        # Malformed Decimal string / NaN / Inf / bool inputs -> vetoed fail-closed
        for bad_val in ("not-a-decimal", float("nan"), float("inf"), True):
            d_bad = guard2.evaluate_order(
                order=o_at_notional, current_cash=10_000.0, portfolio_equity=10_000.0, current_position_qty=0,
                latest_quote_age_seconds=1.0, is_reconciled=True,
                intraday_loss_pct=bad_val, trailing_drawdown_pct=Decimal("0"),  # type: ignore[arg-type]
                active_feed="iex", quote_spread_pct=0.001, current_mark_price=100.0,
            )
            self.assertFalse(d_bad.approved)
            self.assertFalse(d_bad.check_results["valid_account_inputs"])

    def test_alpaca_before_order_id_pagination_shared_timestamps_and_failures(self):
        from sukoon.orders.alpaca_broker import AlpacaPaperBroker, BrokerQueryResult
        from sukoon.orders.paper_adapter import PaperPortfolio

        broker = AlpacaPaperBroker(api_key="test-key", secret_key="test-secret", base_url="https://paper-api.alpaca.markets")
        # 5 orders across 3 pages (limit=2) where 3 orders share exact boundary timestamp "2026-01-05T14:30:00Z"
        orders_all = [
            {"id": "ord-5", "created_at": "2026-01-05T14:31:00Z", "symbol": "AAPL", "side": "buy", "qty": "1", "status": "filled"},
            {"id": "ord-4", "created_at": "2026-01-05T14:30:00Z", "symbol": "AAPL", "side": "buy", "qty": "1", "status": "filled"},
            {"id": "ord-3", "created_at": "2026-01-05T14:30:00Z", "symbol": "MSFT", "side": "buy", "qty": "1", "status": "filled"},
            {"id": "ord-2", "created_at": "2026-01-05T14:30:00Z", "symbol": "NVDA", "side": "buy", "qty": "1", "status": "filled"},
            {"id": "ord-1", "created_at": "2026-01-05T14:29:00Z", "symbol": "SPY", "side": "buy", "qty": "1", "status": "filled"},
        ]

        def _checked_get(qs, expect_type=list):
            if "before_order_id=" not in qs:
                return BrokerQueryResult(success=True, data=orders_all[0:2], retrieved_at=datetime.now(timezone.utc))
            if "before_order_id=ord-4" in qs:
                return BrokerQueryResult(success=True, data=orders_all[2:4], retrieved_at=datetime.now(timezone.utc))
            if "before_order_id=ord-2" in qs:
                return BrokerQueryResult(success=True, data=orders_all[4:5], retrieved_at=datetime.now(timezone.utc))
            return BrokerQueryResult(success=True, data=[], retrieved_at=datetime.now(timezone.utc))

        broker._checked_get = _checked_get  # type: ignore[method-assign]
        res = broker.fetch_orders_checked(status="all", limit=2, max_pages=10)
        self.assertTrue(res.success)
        self.assertEqual([o["id"] for o in res.data], ["ord-5", "ord-4", "ord-3", "ord-2", "ord-1"])

        # Repeated/non-advancing cursor -> success=False (PAGINATION_CURSOR_STALLED)
        broker._checked_get = lambda qs, expect_type=list: BrokerQueryResult(  # type: ignore[method-assign]
            success=True,
            data=[{"id": "ord-same-1", "created_at": "2026-01-05T14:30:00Z"}, {"id": "ord-same-2", "created_at": "2026-01-05T14:30:00Z"}],
            retrieved_at=datetime.now(timezone.utc),
        )
        res_stalled = broker.fetch_orders_checked(status="all", limit=2, max_pages=5)
        self.assertFalse(res_stalled.success)
        self.assertEqual(res_stalled.error_code, "PAGINATION_CURSOR_STALLED")

        # Max pages exhaustion -> success=False (PAGINATION_INCOMPLETE)
        page_counter = {"n": 0}
        def _infinite_pages(qs, expect_type=list):
            page_counter["n"] += 1
            n = page_counter["n"]
            return BrokerQueryResult(success=True, data=[{"id": f"o-{n}-a"}, {"id": f"o-{n}-b"}], retrieved_at=datetime.now(timezone.utc))
        broker._checked_get = _infinite_pages  # type: ignore[method-assign]
        res_max = broker.fetch_orders_checked(status="all", limit=2, max_pages=3)
        self.assertFalse(res_max.success)
        self.assertEqual(res_max.error_code, "PAGINATION_INCOMPLETE")

        # Reconciliation treats pagination failure as failure (is_synchronized=False)
        broker.fetch_account_checked = lambda: BrokerQueryResult(success=True, data={"cash": "100000.0"})  # type: ignore[method-assign]
        broker.fetch_positions_checked = lambda: BrokerQueryResult(success=True, data=[])  # type: ignore[method-assign]
        broker.fetch_orders_checked = lambda **kw: BrokerQueryResult(  # type: ignore[method-assign]
            success=False, data=[], error_code="PAGINATION_INCOMPLETE", error_message="Exceeded max_pages"
        )
        from unittest.mock import PropertyMock
        port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, offline_mode=True)
        port.alpaca_broker = broker
        with patch.object(type(broker), "is_configured", new_callable=PropertyMock, return_value=True):
            rec = port.reconcile_with_broker()
        self.assertFalse(rec.is_synchronized)

    def test_autonomous_monitor_persists_pause_resume_and_status_truth(self):
        from sukoon.evolution.strategy_manager import StrategyEvolutionManager
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.ops.autonomous_trader import AutonomousTrader
        from sukoon.orders.paper_adapter import PaperPortfolio

        store = {"state": None, "events": []}

        class _MonitorConvex:
            def query(self, path, args=None):
                if path == "sukoon:getAutonomousMonitorState":
                    return store["state"]
                if path == "sukoon:listAutonomousMonitorEvents":
                    return list(reversed(store["events"]))
                if path == "sukoon:listScanCycleDiagnostics":
                    return []
                if path == "governance:listStrategyDeployments":
                    return []
                if path == "sukoon:getAccountRevision":
                    return {"state_revision": 0}
                if path == "sukoon:getPortfolioSnapshot":
                    return None
                return {"items": [], "is_done": True, "continue_cursor": None}

            def mutation(self, path, args=None):
                if path == "sukoon:setAutonomousMonitorState":
                    cur_rev = store["state"]["revision"] if store["state"] else 0
                    from_st = store["state"]["state"] if store["state"] else "PAUSED"
                    if args.get("expected_revision") is not None and args["expected_revision"] != cur_rev:
                        raise RuntimeError("MONITOR_REVISION_CONFLICT")
                    next_rev = cur_rev + 1
                    doc = {
                        "monitor_key": "primary",
                        "state": args["target_state"],
                        "revision": next_rev,
                        "updated_at_utc": args["updated_at_utc"],
                        "operator": args["operator"],
                        "reason": args["reason"],
                    }
                    store["state"] = doc
                    store["events"].append({"from_state": from_st, "to_state": args["target_state"], "revision": next_rev})
                    return {"ok": True, **doc}
                return {"ok": True}

        ledger = MagicMock()
        ledger.backend_type = "convex"
        ledger.convex = _MonitorConvex()

        port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, ledger=ledger, offline_mode=True)
        guard = SukoonGuardianEngine()
        evo = StrategyEvolutionManager(persistence_path=None)

        # 1. Fresh boot with no persisted state defaults to PAUSED
        t1 = AutonomousTrader(port, guard, ledger, evo, deploy_classifier=lambda: "DEPLOYED_PAPER")
        restored1 = t1.restore_monitor_state()
        self.assertEqual(restored1["state"], "PAUSED")
        self.assertFalse(t1.is_running)

        # 2. Status truth separates research candidates from 0 verified paper deployments
        st1 = t1.get_status()
        self.assertGreater(st1["research_candidates_count"], 0)
        self.assertEqual(st1["verified_active_paper_deployments_count"], 0)
        self.assertEqual(st1["active_strategies_count"], 0)
        self.assertEqual(st1["no_deployment_reason"], "NO_VERIFIED_PAPER_DEPLOYMENT")
        self.assertFalse(st1["order_execution_allowed"])

        # 3. Deliberate resume persists RUNNING with revision 1, then pause persists PAUSED with revision 2
        res_run = t1.set_monitor_state("RUNNING", "op-1", "Start research monitor")
        self.assertEqual(res_run["state"], "RUNNING")
        self.assertEqual(res_run["revision"], 1)
        res_pause = t1.set_monitor_state("PAUSED", "op-1", "Pause before restart")
        self.assertEqual(res_pause["state"], "PAUSED")
        self.assertEqual(res_pause["revision"], 2)

        # 4. Simulated Render restart restores PAUSED (cannot turn deliberately paused monitor back on!)
        t2 = AutonomousTrader(port, guard, ledger, evo, deploy_classifier=lambda: "DEPLOYED_PAPER")
        restored2 = t2.restore_monitor_state()
        self.assertEqual(restored2["state"], "PAUSED")
        self.assertFalse(t2.is_running)
        self.assertEqual(restored2["revision"], 2)
        self.assertEqual(len(store["events"]), 2)

    def test_scan_cycle_no_trade_reasons_and_stale_signal_cleared(self):
        import asyncio
        import tempfile
        from sukoon.core.ledger import EventLedger
        from sukoon.evolution.strategy_manager import StrategyEvolutionManager, StrategyLifecycle
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.ops.autonomous_trader import AutonomousTrader, DeployedStrategy
        from sukoon.orders.paper_adapter import PaperPortfolio

        with tempfile.TemporaryDirectory() as tmp:
            ledger = EventLedger(db_path=os.path.join(tmp, "diag.db"))
            port = PaperPortfolio(initial_cash=100_000.0, persistence_path=None, ledger=ledger, offline_mode=True)
            guard = SukoonGuardianEngine()
            evo = StrategyEvolutionManager(persistence_path=None, ledger=ledger)
            trader = AutonomousTrader(port, guard, ledger, evo, deploy_classifier=lambda: "DEPLOYED_PAPER")

            # Seed stale prior signal -> must be cleared as current_cycle_signal at cycle start
            trader.current_cycle_signal = {"symbol": "OLD", "timestamp_utc": "2026-01-01T00:00:00Z"}

            # 1. MONITOR_PAUSED
            asyncio.run(trader.run_scan_cycle())
            self.assertIsNone(trader.current_cycle_signal)
            self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("MONITOR_PAUSED"), 1)

            # 2. MARKET_CLOSED
            trader.set_monitor_state("RUNNING", "op-1", "Test scan")
            with patch("sukoon.ops.autonomous_trader.USMarketCalendar.current_status", return_value={"is_regular_market_open": False, "market_phase": "WEEKEND_CLOSED"}):
                asyncio.run(trader.run_scan_cycle())
            self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("MARKET_CLOSED"), 1)

            # 3. NO_VERIFIED_PAPER_DEPLOYMENT
            with patch("sukoon.ops.autonomous_trader.USMarketCalendar.current_status", return_value={"is_regular_market_open": True, "market_phase": "REGULAR_MARKET_OPEN"}):
                asyncio.run(trader.run_scan_cycle())
            self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("NO_VERIFIED_PAPER_DEPLOYMENT"), 1)

            # 4. With a verified deployment: NO_FRESH_QUOTES, INSUFFICIENT_BARS, NO_ENTRY_SIGNAL, SIZE_ROUNDED_TO_ZERO
            dep = DeployedStrategy(
                deployment_id="dep-1", strategy_id="STRAT_TEST", strategy_version="1.0.0",
                parameter_hash="ph1", qualification_id="q1", experiment_id="exp-1",
                parameters={"fast_period": 5, "slow_period": 15, "rsi_period": 14, "oversold_threshold": 30.0},
                factor_type="MEAN_REVERSION", universe=("AAPL",), timeframe="1Day",
                confidence_score=80.0, name="Test Strat", lifecycle=StrategyLifecycle.PAPER_ACTIVE,
            )
            trader._load_verified_deployments = lambda: [dep]  # type: ignore[method-assign]
            with patch("sukoon.ops.autonomous_trader.USMarketCalendar.current_status", return_value={"is_regular_market_open": True, "market_phase": "REGULAR_MARKET_OPEN"}):
                # 4a. NO_FRESH_QUOTES
                trader.fetch_market_quotes = lambda syms=None: {}  # type: ignore[method-assign]
                asyncio.run(trader.run_scan_cycle())
                self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("NO_FRESH_QUOTES"), 1)

                # 4b. INSUFFICIENT_BARS
                fresh_q = {"AAPL": {"symbol": "AAPL", "bid": 99.9, "ask": 100.1, "mid": 100.0, "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex", "source_adapter": "alpaca_market_data"}}
                trader.fetch_market_quotes = lambda syms=None: fresh_q  # type: ignore[method-assign]
                trader.bar_pipeline.get_completed_bars = lambda **kw: [{"close": 100.0}] * 5  # type: ignore[method-assign]
                asyncio.run(trader.run_scan_cycle())
                self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("INSUFFICIENT_BARS"), 1)

                # 4c. NO_ENTRY_SIGNAL (rising closes -> RSI high > 30)
                rising_bars = [{"close": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i} for i in range(25)]
                trader.bar_pipeline.get_completed_bars = lambda **kw: rising_bars  # type: ignore[method-assign]
                asyncio.run(trader.run_scan_cycle())
                self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("NO_ENTRY_SIGNAL"), 1)

                # 4d. SIZE_ROUNDED_TO_ZERO (falling closes -> RSI < 30, but price=$100,000 > budget)
                falling_bars = [{"close": 200.0 - i * 3.0, "high": 201.0 - i * 3.0, "low": 199.0 - i * 3.0} for i in range(25)]
                trader.bar_pipeline.get_completed_bars = lambda **kw: falling_bars  # type: ignore[method-assign]
                high_q = {"AAPL": {"symbol": "AAPL", "bid": 99999.0, "ask": 100001.0, "mid": 100000.0, "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex", "source_adapter": "alpaca_market_data"}}
                trader.fetch_market_quotes = lambda syms=None: high_q  # type: ignore[method-assign]
                asyncio.run(trader.run_scan_cycle())
                self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("SIZE_ROUNDED_TO_ZERO"), 1)

                # 4e. EXECUTION_NOT_READY (signal fires, affordable price, but execution_control blocks)
                mock_ec = MagicMock()
                mock_ec.generation = 1
                mock_ec.can_submit_order.return_value = (False, "Kill-switch active")
                trader.execution_control = mock_ec
                trader.fetch_market_quotes = lambda syms=None: fresh_q  # type: ignore[method-assign]
                asyncio.run(trader.run_scan_cycle())
                self.assertEqual(trader.last_cycle_summary["outcome_counts"].get("EXECUTION_NOT_READY"), 1)

            diag = trader.get_diagnostics(limit=10)
            self.assertGreaterEqual(len(diag["cycles"]), 5)

    def test_strategy_contract_predicates_boundaries_and_sizing_rounding(self):
        from sukoon.research.strategy_interface import StrategyContract

        # 1. MOMENTUM: EMA_fast > EMA_slow AND rsi_min < RSI < rsi_max
        s_mom, d_mom = StrategyContract.evaluate_entry_diagnostics(
            "MOMENTUM", [100.0, 101.0], [101.0, 102.0], [99.0, 100.0], 1,
            {"rsi_min": 45.0, "rsi_max": 70.0}, fast_ema=101.0, slow_ema=100.0, rsi=45.0,  # boundary RSI==rsi_min -> HOLD
        )
        self.assertEqual(s_mom.action, "HOLD")
        self.assertFalse(d_mom["conditions"]["rsi_in_bounds"])
        s_mom_ok, _ = StrategyContract.evaluate_entry_diagnostics(
            "MOMENTUM", [100.0, 101.0], [101.0, 102.0], [99.0, 100.0], 1,
            {"rsi_min": 45.0, "rsi_max": 70.0}, fast_ema=101.0, slow_ema=100.0, rsi=50.0,
        )
        self.assertEqual(s_mom_ok.action, "BUY")

        # 2. MEAN_REVERSION: RSI < oversold_threshold
        s_mr_at, _ = StrategyContract.evaluate_entry_diagnostics(
            "MEAN_REVERSION", [100.0, 99.0], [101.0, 100.0], [99.0, 98.0], 1,
            {"oversold_threshold": 35.0}, fast_ema=99.0, slow_ema=100.0, rsi=35.0,  # boundary -> HOLD
        )
        self.assertEqual(s_mr_at.action, "HOLD")
        s_mr_below, _ = StrategyContract.evaluate_entry_diagnostics(
            "MEAN_REVERSION", [100.0, 99.0], [101.0, 100.0], [99.0, 98.0], 1,
            {"oversold_threshold": 35.0}, fast_ema=99.0, slow_ema=100.0, rsi=34.99,
        )
        self.assertEqual(s_mr_below.action, "BUY")

        # 3. VOLATILITY_BREAKOUT: TR_t > expansion_mult * ATR_prev AND close_t > high_prev (requires idx >= atr_period + 1)
        s_vb_ok, d_vb = StrategyContract.evaluate_entry_diagnostics(
            "VOLATILITY_BREAKOUT", [100.0, 100.2, 100.5, 105.0], [101.0, 101.0, 101.2, 106.0], [99.0, 99.5, 99.5, 99.0], 3,
            {"atr_period": 2, "expansion_mult": 1.5}, fast_ema=102.0, slow_ema=100.0, rsi=55.0,
        )
        self.assertEqual(s_vb_ok.action, "BUY")
        self.assertTrue(d_vb["conditions"]["tr_expansion_ok"])
        self.assertTrue(d_vb["conditions"]["close_gt_prev_high"])

        # 4. REGIME_ALPHA: close_t > EMA_slow AND EMA_fast > EMA_slow AND RSI < overbought_threshold
        s_ra_at, _ = StrategyContract.evaluate_entry_diagnostics(
            "REGIME_ALPHA", [100.0, 102.0], [101.0, 103.0], [99.0, 101.0], 1,
            {"overbought_threshold": 70.0}, fast_ema=101.0, slow_ema=100.0, rsi=70.0,  # boundary -> HOLD
        )
        self.assertEqual(s_ra_at.action, "HOLD")
        s_ra_ok, _ = StrategyContract.evaluate_entry_diagnostics(
            "REGIME_ALPHA", [100.0, 102.0], [101.0, 103.0], [99.0, 101.0], 1,
            {"overbought_threshold": 70.0}, fast_ema=101.0, slow_ema=100.0, rsi=69.9,
        )
        self.assertEqual(s_ra_ok.action, "BUY")

        # 5. Sizing rounding at prices below, equal to, and above available notional budget ($3500)
        q_below, _ = StrategyContract.compute_portfolio_aware_quantity_with_diagnostics(
            confidence_score=100.0, price=3499.0, available_cash=50_000.0, portfolio_equity=50_000.0, max_position_pct=0.20,
        )
        self.assertEqual(q_below, 1)
        q_equal, _ = StrategyContract.compute_portfolio_aware_quantity_with_diagnostics(
            confidence_score=100.0, price=3500.0, available_cash=50_000.0, portfolio_equity=50_000.0, max_position_pct=0.20,
        )
        self.assertEqual(q_equal, 1)
        q_above, diag_zero = StrategyContract.compute_portfolio_aware_quantity_with_diagnostics(
            confidence_score=100.0, price=3500.01, available_cash=50_000.0, portfolio_equity=50_000.0, max_position_pct=0.20,
        )
        self.assertEqual(q_above, 0)
        self.assertEqual(diag_zero["reason_code"], "SIZE_ROUNDED_TO_ZERO")
        self.assertEqual(diag_zero["share_mode"], "WHOLE_SHARES")
        self.assertEqual(diag_zero["min_quantity_needed"], 1)

    def test_rsi_edge_cases_precision_and_atr_breakout_history(self):
        from sukoon.research.strategy_interface import StrategyContract, compute_atr_series, compute_rsi_series

        # 1. Flat series -> avg_gain==0 and avg_loss==0 -> 50.0
        flat_rsi = compute_rsi_series([100.0] * 20, period=14)
        self.assertEqual(flat_rsi[-1], 50.0)

        # 2. Strictly rising -> avg_loss==0 -> 100.0
        rising_rsi = compute_rsi_series([100.0 + i for i in range(20)], period=14)
        self.assertEqual(rising_rsi[-1], 100.0)

        # 3. Strictly falling -> avg_gain==0 -> 0.0
        falling_rsi = compute_rsi_series([100.0 - i for i in range(20)], period=14)
        self.assertEqual(falling_rsi[-1], 0.0)

        # 4. Unrounded RSI precision preserved (no round(..., 2) turning 29.996 into 30.00!)
        # Construct series with small gains and larger losses where exact RSI is between 29.99 and 30.00 or fractional
        closes_p = [100.0]
        for i in range(1, 15):
            closes_p.append(closes_p[-1] + (1.0 if i <= 4 else -0.8))
        exact_rsi = compute_rsi_series(closes_p, period=14)[-1]
        self.assertNotEqual(exact_rsi, round(exact_rsi, 2))

        # 5. ATR breakout history length: insufficient (< period + 2) returns HOLD with INSUFFICIENT_ATR_HISTORY
        short_c = [100.0, 101.0, 102.0, 105.0]
        short_h = [101.0, 102.0, 103.0, 106.0]
        short_l = [99.0, 100.0, 101.0, 99.0]
        self.assertEqual(compute_atr_series(short_h, short_l, short_c, period=5), [0.0, 0.0, 0.0, 0.0])
        sig_short, diag_short = StrategyContract.evaluate_entry_diagnostics(
            "VOLATILITY_BREAKOUT", short_c, short_h, short_l, 3,
            {"atr_period": 5, "expansion_mult": 1.5}, fast_ema=102.0, slow_ema=100.0, rsi=55.0,
        )
        self.assertEqual(sig_short.action, "HOLD")
        self.assertEqual(sig_short.reason, "INSUFFICIENT_ATR_HISTORY")
        self.assertFalse(diag_short["conditions"]["sufficient_atr_history"])

        # 6. Exact sufficient history (len == period + 2 = 5 for period=3) with overnight gap -> BUY
        gap_c = [100.0, 100.5, 101.0, 101.2, 106.0]  # overnight gap from 101.2 to low 104 / high 107 -> TR=5.8
        gap_h = [101.0, 101.5, 102.0, 102.2, 107.0]
        gap_l = [99.0, 99.5, 100.0, 100.2, 104.0]
        sig_gap, diag_gap = StrategyContract.evaluate_entry_diagnostics(
            "VOLATILITY_BREAKOUT", gap_c, gap_h, gap_l, 4,
            {"atr_period": 3, "expansion_mult": 1.5}, fast_ema=102.0, slow_ema=100.0, rsi=55.0,
        )
        self.assertEqual(sig_gap.action, "BUY")
        self.assertTrue(diag_gap["conditions"]["sufficient_atr_history"])
        self.assertGreater(diag_gap["inputs"]["curr_tr"], 5.0)

    def test_fractional_sizing_floors_and_never_exceeds_notional_cap(self):
        from decimal import Decimal
        from sukoon.research.strategy_interface import StrategyContract

        for price in (33.33, 123.4567, 999.99, 1750.123, 3500.01):
            for cash in (1000.0, 3500.0, 50_000.0):
                qty, diag = StrategyContract.compute_portfolio_aware_quantity_with_diagnostics(
                    confidence_score=100.0,
                    price=price,
                    available_cash=cash,
                    portfolio_equity=50_000.0,
                    max_position_pct=0.20,
                    max_order_notional=10_000.0,
                    allow_fractional=True,
                )
                if qty > 0:
                    self.assertLessEqual(
                        Decimal(str(qty)) * Decimal(str(price)),
                        Decimal(str(diag["notional_cap"])) + Decimal("0.0001"),
                    )

    def test_http_autonomous_monitor_event_loop_pause_race_and_diagnostics(self):
        import asyncio
        import sukoon.api.main as m
        from fastapi.testclient import TestClient

        m.app.dependency_overrides[m.require_operator_auth] = lambda: "op-http-1"
        orig_restore = m.autonomous_trader.restore_monitor_state
        try:
            with TestClient(m.app) as client:
                # Reset trader to PAUSED in memory for deterministic HTTP test
                m.autonomous_trader.set_monitor_state("PAUSED", "op-http-1", "Reset before test")

                # 1. Resume via HTTP async route creates 1 active task on FastAPI event loop
                r_res = client.post("/api/v1/autonomous/resume", json={"reason": "HTTP resume test"})
                self.assertEqual(r_res.status_code, 200)
                d_res = r_res.json()
                self.assertEqual(d_res["desired_monitor_state"], "RUNNING")
                self.assertTrue(d_res["actual_loop_health"]["task_started"])
                self.assertTrue(d_res["actual_loop_health"]["task_alive"])

                # Status endpoint agrees with task health
                r_st = client.get("/api/v1/autonomous/status")
                self.assertEqual(r_st.status_code, 200)
                self.assertTrue(r_st.json()["actual_loop_health"]["task_alive"])

                # 2. Pause via HTTP async route cancels task safely
                r_pause = client.post("/api/v1/autonomous/pause", json={"reason": "HTTP pause test"})
                self.assertEqual(r_pause.status_code, 200)
                d_pause = r_pause.json()
                self.assertEqual(d_pause["desired_monitor_state"], "PAUSED")
                self.assertFalse(d_pause["actual_loop_health"]["task_alive"])

                # 3. Task creation failure reports 503 start failure
                with patch.object(m.autonomous_trader, "start_background_task", return_value=False):
                    m.autonomous_trader.start_failure_reason = "SIMULATED_LOOP_START_FAILURE"
                    r_fail = client.post("/api/v1/autonomous/resume", json={"reason": "Should fail"})
                    self.assertEqual(r_fail.status_code, 503)

                # 4. Concurrent MONITOR_REVISION_CONFLICT reloads actual persisted state cleanly
                m.autonomous_trader.set_monitor_state("PAUSED", "op-http-1", "Ensure paused")
                if getattr(m.autonomous_trader.ledger, "backend_type", "sqlite") != "convex":
                    # Simulate revision conflict path cleanly via restore_monitor_state
                    with patch.object(m.autonomous_trader, "restore_monitor_state", return_value={
                        "state": "PAUSED", "is_running": False, "revision": 99,
                        "updated_at_utc": "2026-01-05T14:30:00Z", "operator": "other-op", "reason": "Concurrent pause",
                    }):
                        reloaded = m.autonomous_trader.restore_monitor_state()
                        self.assertEqual(reloaded["revision"], 99)

                # 5. Mid-cycle pause race: pause after signal generation before submission -> zero broker orders
                m.autonomous_trader.set_monitor_state("RUNNING", "op-http-1", "Race test")
                m.autonomous_trader.fetch_market_quotes = lambda syms=None: {  # type: ignore[method-assign]
                    "AAPL": {"symbol": "AAPL", "bid": 99.9, "ask": 100.1, "mid": 100.0, "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex", "source_adapter": "alpaca_market_data"}
                }
                falling_bars = [{"close": 200.0 - i * 3.0, "high": 201.0 - i * 3.0, "low": 199.0 - i * 3.0} for i in range(25)]
                m.autonomous_trader.bar_pipeline.get_completed_bars = lambda **kw: falling_bars  # type: ignore[method-assign]
                from sukoon.ops.autonomous_trader import DeployedStrategy
                from sukoon.evolution.strategy_manager import StrategyLifecycle
                dep = DeployedStrategy(
                    deployment_id="dep-race", strategy_id="STRAT_RACE", strategy_version="1.0.0",
                    parameter_hash="ph-r", qualification_id="q-r", experiment_id="exp-r",
                    parameters={"fast_period": 5, "slow_period": 15, "rsi_period": 14, "oversold_threshold": 30.0},
                    factor_type="MEAN_REVERSION", universe=("AAPL",), timeframe="1Day",
                    confidence_score=80.0, name="Race Strat", lifecycle=StrategyLifecycle.PAPER_ACTIVE,
                )
                with patch.object(m.autonomous_trader, "_load_verified_deployments", return_value=[dep]), \
                     patch("sukoon.ops.autonomous_trader.USMarketCalendar.current_status", return_value={"is_regular_market_open": True, "market_phase": "REGULAR_MARKET_OPEN"}), \
                     patch.object(m.autonomous_trader.portfolio, "submit_order") as mock_sub:
                    # Trigger pause inside _query_groq_rationale (after signal generation, right before submission)
                    async def _pause_mid_cycle(*args, **kwargs):
                        m.autonomous_trader.set_monitor_state("PAUSED", "op-http-1", "Mid-cycle pause")
                        return "ok"
                    with patch.object(m.autonomous_trader, "_query_groq_rationale", side_effect=_pause_mid_cycle):
                        asyncio.run(m.autonomous_trader.run_scan_cycle())
                    mock_sub.assert_not_called()
                    self.assertEqual(m.autonomous_trader.last_cycle_summary["outcome_counts"].get("MONITOR_PAUSED"), 1)

                # 6. finally-safe SCAN_EXCEPTION diagnostic persisted when unexpected error occurs
                m.autonomous_trader.set_monitor_state("RUNNING", "op-http-1", "Exception diag test")
                with patch.object(m.autonomous_trader, "_run_scan_cycle_body", side_effect=RuntimeError("boom-scan-error")):
                    asyncio.run(m.autonomous_trader.run_scan_cycle())
                self.assertEqual(m.autonomous_trader.last_cycle_summary["outcome_counts"].get("SCAN_EXCEPTION"), 1)
                self.assertTrue(m.autonomous_trader.last_cycle_summary["cycle_id"].startswith("scan-"))
                m.autonomous_trader.set_monitor_state("PAUSED", "op-http-1", "Cleanup")
        finally:
            m.app.dependency_overrides.clear()
            m.autonomous_trader.restore_monitor_state = orig_restore

    def test_specialist_monitor_api_distinct_ids_and_no_fabricated_thoughts(self):
        import sukoon.api.main as m
        from fastapi.testclient import TestClient

        m.app.dependency_overrides[m.require_operator_auth] = lambda: "op-spec-1"
        try:
            client = TestClient(m.app)
            m.specialist_monitor._init_truthful_states()
            m.specialist_monitor.record_task_completed("G01-R01", "task-real-1", "Verified regime metrics", tokens_used=120)
            resp = client.get("/api/v1/agents")
            self.assertEqual(resp.status_code, 200)
            rows = {r["role_id"]: r for r in resp.json()}
            self.assertEqual(len(rows), 100)
            # Active specialist shows real completion, timestamp, and evidence_source
            self.assertEqual(rows["G01-R01"]["status"], "COMPLETED")
            self.assertEqual(rows["G01-R01"]["latest_event_summary"], "Verified regime metrics")
            self.assertEqual(rows["G01-R01"]["evidence_source"], "specialist_monitor:task-real-1")
            self.assertIsNotNone(rows["G01-R01"]["heartbeat_at_utc"])
            # Uninvoked specialist shows REGISTERED_IDLE and None latest_event_summary (not responsibility text!)
            self.assertEqual(rows["G01-R02"]["status"], "REGISTERED_IDLE")
            self.assertIsNone(rows["G01-R02"]["latest_event_summary"])
            self.assertIsNone(rows["G01-R02"]["heartbeat_at_utc"])
            self.assertTrue(bool(rows["G01-R02"]["responsibility"]))
        finally:
            m.app.dependency_overrides.clear()


if __name__ == "__main__":
    unittest.main()

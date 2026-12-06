import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from sukoon.core.clock import USMarketCalendar
from sukoon.core.events import EventEnvelope, EventType
from sukoon.core.ledger import EventLedger, resolve_database_path
from sukoon.cortex.runtime import CortexRuntime
from sukoon.data.market_data import TimeframeBarPipeline
from sukoon.evolution.strategy_manager import StrategyEvolutionManager, StrategyFactor, StrategyLifecycle
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.autonomous_trader import AutonomousTrader
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio, compute_incremental_fill_price
from sukoon.research.backtest import BacktestEngine
from sukoon.research.saig import SAIGEngine
from sukoon.research.strategy_interface import (
    StrategyContract,
    compute_ema_series,
    compute_rsi_series,
    normalize_parameters,
)
from sukoon.research.validation import ExperimentRegistry, ValidationEngine


def _make_bars(n: int = 120, start_price: float = 100.0, step: float = 0.25):
    base = datetime(2025, 6, 2, 13, 30, tzinfo=timezone.utc)
    bars = []
    px = start_price
    for i in range(n):
        ts = (base + timedelta(days=i)).isoformat()
        o = round(px, 4)
        c = round(px + (step if i % 3 != 0 else -step * 0.4), 4)
        h = round(max(o, c) + 0.8, 4)
        l = round(min(o, c) - 0.6, 4)
        bars.append({
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 10000 + i * 50,
            "timestamp_utc": ts,
            "feed": "iex",
        })
        px = c
    return bars


class TestEndToEndV1Repairs(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "sukoon_test.db")
        self.ledger = EventLedger(db_path=self.db_path)

    def tearDown(self):
        USMarketCalendar.clear_exchange_calendar_cache()
        self.tmpdir.cleanup()

    def test_1_durable_storage_fk_migration_and_backup_restore(self):
        # 1a. resolve_database_path refuses unsupported postgres without driver
        with self.assertRaises(RuntimeError):
            resolve_database_path(database_url="postgresql://user:pass@localhost:5432/sukoon")
        self.assertEqual(resolve_database_path(database_url="sqlite:///data/test.db"), "data/test.db")

        # 1b. verify_read_write performs real write/read/delete probe
        self.assertTrue(self.ledger.verify_read_write())

        # 1c. FK enforcement on every connection
        conn = self.ledger._get_connection()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO event_outbox (event_id, event_type, destination, status, created_at_utc) VALUES ('missing-ev', 'T', 'D', 'PENDING', '2025-01-01')"
                )
        finally:
            conn.close()

        # 1d. Full legacy JSON migration (portfolio positions, fractional lots, orders, strategy list)
        pjson = os.path.join(self.tmpdir.name, "legacy_port.json")
        with open(pjson, "w", encoding="utf-8") as f:
            json.dump({
                "initial_cash": 100000.0,
                "cash": 88888.5,
                "start_of_day_equity": 100000.0,
                "peak_equity": 101500.0,
                "realized_pnl": "250.75",
                "positions": {"AAPL": 1.25},
                "cost_basis": {"AAPL": 180.5},
                "idempotency_keys": {"legacy-ik-1": "ord-legacy-1"},
                "processed_fill_ids": ["ord-legacy-1:cum:1.25"],
                "order_intents": {
                    "ord-legacy-1": {
                        "order_id": "ord-legacy-1",
                        "client_order_id": "clord-legacy-1",
                        "strategy_id": "AUTO_EMA_TREND_MOMENTUM",
                        "symbol": "AAPL",
                        "action": "BUY",
                        "order_type": "LIMIT",
                        "quantity": 1.25,
                        "filled_quantity": 1.25,
                        "filled_avg_price": 180.5,
                        "current_state": "FILLED",
                        "environment": "PAPER",
                    }
                },
                "history": [
                    {"order_id": "ord-legacy-1", "symbol": "AAPL", "action": "BUY", "filled_quantity": 1.25, "filled_avg_price": 180.5, "status": "FILLED"}
                ],
            }, f)
        sjson = os.path.join(self.tmpdir.name, "legacy_strats.json")
        with open(sjson, "w", encoding="utf-8") as f:
            json.dump({
                "strategies": [
                    {
                        "strategy_id": "LEGACY_STRAT_1",
                        "name": "Legacy Momentum",
                        "hypothesis": "Test legacy list import",
                        "factor_type": "MOMENTUM",
                        "universe": ["SPY"],
                        "timeframe": "1Day",
                        "parameters": {"fast_period": 9, "slow_period": 21},
                        "lifecycle": "INCUBATING",
                        "confidence_score": 60.0,
                    }
                ]
            }, f)

        mig1 = self.ledger.migrate_legacy_json_if_empty(portfolio_json_path=pjson, strategies_json_path=sjson)
        self.assertTrue(mig1["portfolio"])
        self.assertTrue(mig1["strategies"])
        self.assertEqual(mig1["imported"]["fifo_lots"], 1)
        self.assertEqual(mig1["imported"]["order_intents"], 1)
        self.assertEqual(mig1["imported"]["fill_events"], 1)
        self.assertEqual(mig1["imported"]["strategies"], 1)

        # Verify restored PaperPortfolio has exact fractional position and realized PnL
        restored_port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        self.assertEqual(Decimal(str(restored_port.positions["AAPL"])), Decimal("1.25"))
        self.assertEqual(restored_port.realized_pnl, Decimal("250.75"))

        # Repeated migration never overwrites populated DB
        with open(pjson, "w", encoding="utf-8") as f:
            json.dump({"initial_cash": 100000.0, "cash": 11111.0}, f)
        mig2 = self.ledger.migrate_legacy_json_if_empty(portfolio_json_path=pjson, strategies_json_path=sjson)
        self.assertFalse(mig2["portfolio"])
        self.assertEqual(mig2["skipped"]["portfolio"], 1)

        # Corrupt JSON fails safely and reports error
        corrupt_json = os.path.join(self.tmpdir.name, "corrupt.json")
        with open(corrupt_json, "w", encoding="utf-8") as f:
            f.write("{broken json")
        mig_bad = self.ledger.migrate_legacy_json_if_empty(portfolio_json_path=corrupt_json)
        self.assertEqual(mig_bad["failed"]["portfolio"], 1)
        self.assertTrue(len(mig_bad["errors"]) >= 1)

        # DEPLOYED_PAPER refuses ephemeral local SQLite unless durable disk verified or explicitly allowed
        state_mgr = SystemStateManager(persistence_path=None, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=self.ledger)
        gate_dep = ExecutionReadinessGate(state_mgr, restored_port, guardian, self.ledger, tg, lambda: "DEPLOYED_PAPER")
        dep_res = gate_dep.evaluate()
        self.assertEqual(dep_res.checks.get("durable_storage"), "FAIL")

        # 1e. Backup & restore
        ev = EventEnvelope.create(EventType.SYSTEM_STARTED, "test", {"ok": True}, environment="PAPER")
        self.ledger.append(ev)
        bak_path = os.path.join(self.tmpdir.name, "backup.db")
        bak = self.ledger.create_backup(bak_path)
        self.assertTrue(bak["integrity"]["intact"])
        restored = self.ledger.restore_from_backup(bak_path)
        self.assertTrue(restored["intact"])
        self.assertEqual(restored["total_events"], 1)

    def test_2_and_3_fractional_fifo_restart_oversell_and_cross_process_idempotency(self):
        # Fractional FIFO buy lots + partial sell + restart recovery from DB (without JSON!)
        p1 = PaperPortfolio(initial_cash=10000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        o1 = Order.create("s1", "1.0.0", "AAPL", OrderAction.BUY, 0.1, limit_price=101.0)
        o1.transition_to(OrderState.VALIDATED)
        o1.transition_to(OrderState.GUARDIAN_APPROVED)
        p1.submit_order(o1, "k-buy-1", 99.9, 100.0)

        o2 = Order.create("s1", "1.0.0", "AAPL", OrderAction.BUY, 0.2, limit_price=111.0)
        o2.transition_to(OrderState.VALIDATED)
        o2.transition_to(OrderState.GUARDIAN_APPROVED)
        p1.submit_order(o2, "k-buy-2", 109.9, 110.0)

        # Binary float 0.1 + 0.2 == 0.3 exact via Decimal
        self.assertEqual(Decimal(str(p1.positions["AAPL"])), Decimal("0.3"))

        # Sell 0.15 -> consumes 0.10 from lot1 + 0.05 from lot2
        o3 = Order.create("s1", "1.0.0", "AAPL", OrderAction.SELL, 0.15, limit_price=119.0)
        o3.transition_to(OrderState.VALIDATED)
        o3.transition_to(OrderState.GUARDIAN_APPROVED)
        p1.submit_order(o3, "k-sell-1", 120.0, 120.1)
        self.assertEqual(Decimal(str(p1.positions["AAPL"])), Decimal("0.15"))

        # Oversell rejected
        o4 = Order.create("s1", "1.0.0", "AAPL", OrderAction.SELL, 0.50, limit_price=119.0)
        o4.transition_to(OrderState.VALIDATED)
        o4.transition_to(OrderState.GUARDIAN_APPROVED)
        with self.assertRaises(ValueError):
            p1.submit_order(o4, "k-oversell", 120.0, 120.1)

        # Simulate process restart: new PaperPortfolio from same DB, NO JSON file
        p2 = PaperPortfolio(initial_cash=10000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        self.assertEqual(Decimal(str(p2.positions["AAPL"])), Decimal("0.15"))
        self.assertAlmostEqual(p2.cash, p1.cash, places=4)
        self.assertEqual(p2.realized_pnl, p1.realized_pnl)

        # Replay append-only fill_events matches snapshot
        replay = p2.rebuild_projections_from_fills()
        self.assertTrue(replay["verified"])
        self.assertEqual(replay["replayed_fills"], 3)

        # Second process/instance attempting duplicate idempotency key is blocked by DB constraint
        dup_order = Order.create("s1", "1.0.0", "MSFT", OrderAction.BUY, 1, limit_price=300.0)
        dup_order.transition_to(OrderState.VALIDATED)
        dup_order.transition_to(OrderState.GUARDIAN_APPROVED)
        with self.assertRaises(ValueError):
            p2.submit_order(dup_order, "k-buy-1", 299.0, 300.0)

    def test_4_portfolio_equity_backtest_dsr_golden_and_experiment_registry(self):
        bars = _make_bars(120, start_price=100.0, step=0.35)
        bt = BacktestEngine.run_historical_backtest(bars=bars, factor_type="MOMENTUM", initial_capital=100000.0)
        self.assertEqual(len(bt["periodic_returns"]), len(bt["equity_curve"]))
        self.assertGreater(len(bt["equity_curve"]), 50)

        # Explicit empty or None periodic_returns NEVER falls back to trade_returns
        insuff_empty = BacktestEngine.calculate_metrics([0.05, 0.04, 0.03], periodic_returns=[])
        self.assertEqual(insuff_empty.evidence_status, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(insuff_empty.sharpe_ratio, 0.0)
        insuff_none = BacktestEngine.calculate_metrics([0.05, 0.04, 0.03], periodic_returns=None)
        self.assertEqual(insuff_none.evidence_status, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(insuff_none.sharpe_ratio, 0.0)

        # DSR golden check (Bailey & Lopez de Prado 2014): higher trials -> lower DSR p-value; non-finite -> 0
        dsr_1 = ValidationEngine.calculate_deflated_sharpe(2.2, trials_count=1, sample_length=252)
        dsr_100 = ValidationEngine.calculate_deflated_sharpe(2.2, trials_count=100, sample_length=252)
        # Real correlation matrix across 4 highly correlated trials -> fewer effective trials than 4 independent
        corr_mat = [
            [1.0, 0.9, 0.9, 0.9],
            [0.9, 1.0, 0.9, 0.9],
            [0.9, 0.9, 1.0, 0.9],
            [0.9, 0.9, 0.9, 1.0],
        ]
        dsr_4 = ValidationEngine.calculate_deflated_sharpe(2.2, trials_count=4, sample_length=252)
        dsr_corr = ValidationEngine.calculate_deflated_sharpe(2.2, trials_count=4, sample_length=252, trial_correlation_matrix=corr_mat)
        self.assertGreater(dsr_1.deflated_sharpe_p_value, dsr_100.deflated_sharpe_p_value)
        self.assertGreater(dsr_corr.deflated_sharpe_p_value, dsr_4.deflated_sharpe_p_value)
        dsr_nan = ValidationEngine.calculate_deflated_sharpe(float("nan"), trials_count=10, sample_length=100)
        self.assertFalse(dsr_nan.is_statistically_significant)

        # ExperimentRegistry deterministic deduplication: repeated audit of same config does NOT inflate trial count
        reg = ExperimentRegistry(ledger=self.ledger)
        saig = SAIGEngine(experiment_registry=reg)
        spec_bad = {"strategy_id": "BAD_1", "version": "1.0.0", "factor_type": "MOMENTUM", "universe": ["SPY"], "parameters": {"fast_period": 30, "slow_period": 10}}
        saig.evaluate_strategy_candidate(spec_bad, in_sample_returns=[0.01] * 20, out_of_sample_returns=[0.01] * 20)
        saig.evaluate_strategy_candidate(spec_bad, in_sample_returns=[0.01] * 20, out_of_sample_returns=[0.01] * 20)
        self.assertEqual(reg.get_trial_count("MOMENTUM"), 1)

        # Materially different parameter config creates a second trial and stores real DSR p-value (not 0.0)
        spec_2 = {"strategy_id": "GOOD_2", "version": "1.0.0", "factor_type": "MOMENTUM", "universe": ["SPY"], "parameters": {"fast_period": 9, "slow_period": 21}}
        saig.evaluate_strategy_candidate(spec_2, in_sample_returns=[0.012, -0.004] * 15, out_of_sample_returns=[0.011, -0.003] * 15)
        self.assertEqual(reg.get_trial_count("MOMENTUM"), 2)
        conn = self.ledger._get_connection()
        try:
            row = conn.execute("SELECT parameters_json FROM experiment_registry WHERE strategy_id = 'GOOD_2'").fetchone()
            self.assertIsNotNone(row)
            p_dsr = json.loads(row[0])["deflated_sharpe_p_value"]
            self.assertGreater(p_dsr, 0.0)
        finally:
            conn.close()

    def test_5_strategy_contract_parity_and_alias_normalization(self):
        # Conflicting aliases rejected
        with self.assertRaises(ValueError):
            normalize_parameters({"expansion_multiplier": 1.5, "expansion_mult": 2.0})
        norm = normalize_parameters({"expansion_multiplier": 1.6, "rsi_threshold": 30.0, "rsi_period": 10})
        self.assertEqual(norm["expansion_mult"], 1.6)
        self.assertEqual(norm["oversold_threshold"], 30.0)
        self.assertEqual(norm["rsi_period"], 10)

        # Genuine separate-path parity: AutonomousTrader.run_scan_cycle vs BacktestEngine
        import asyncio
        bars = _make_bars(60, start_price=100.0, step=0.45)
        closes = [b["close"] for b in bars]
        highs = [b["high"] for b in bars]
        lows = [b["low"] for b in bars]
        params = normalize_parameters({"rsi_period": 10, "fast_period": 5, "slow_period": 15})
        rsis = compute_rsi_series(closes, period=10)
        femas = compute_ema_series(closes, period=5)
        semas = compute_ema_series(closes, period=15)
        sig_bt = StrategyContract.evaluate_entry("MOMENTUM", closes, highs, lows, len(closes) - 1, params, femas[-1], semas[-1], rsis[-1])

        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger)
        for s in list(mgr.strategies.values()):
            s.lifecycle = StrategyLifecycle.PAUSED
        strat = mgr.strategies["AUTO_EMA_TREND_MOMENTUM"]
        strat.lifecycle = StrategyLifecycle.INCUBATING
        strat.parameters = dict(params)
        strat.universe = ["SPY"]
        strat.timeframe = "1Day"

        trader = AutonomousTrader(portfolio=port, guardian=guardian, ledger=self.ledger, evolution_mgr=mgr)
        trader.weekend_replay_mode = True
        trader.bar_pipeline.get_completed_bars = MagicMock(return_value=bars)
        trader.fetch_market_quotes = MagicMock(return_value={
            "SPY": {"symbol": "SPY", "bid": closes[-1] - 0.05, "ask": closes[-1] + 0.05, "mid": closes[-1], "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex"}
        })
        asyncio.run(trader.run_scan_cycle())
        if sig_bt.action == "BUY":
            self.assertIsNotNone(trader.last_signal)
            self.assertEqual(trader.last_signal["action"], "BUY")
            self.assertEqual(trader.last_signal["rsi"], sig_bt.rsi)
        else:
            self.assertTrue(trader.last_signal is None or trader.last_signal["action"] != "BUY")

    def test_6_startup_recovery_and_7_telegram_outbox_reclaim(self):
        state_mgr = SystemStateManager(persistence_path=None, ledger=self.ledger)
        portfolio = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        tg = TelegramAlertDispatcher(mock_mode=False, outbox_path=None, ledger=self.ledger)
        gate = ExecutionReadinessGate(state_mgr, portfolio, guardian, self.ledger, tg, lambda: "LOCAL_DEVELOPMENT")
        ctrl = ExecutionControl(state_mgr, portfolio, guardian, self.ledger, gate)

        rec = ctrl.run_startup_recovery()
        self.assertIn("INTENT_FILL_REPLAY", rec.stages_completed)
        self.assertEqual(rec.final_state, "EXECUTION_ENABLED")

        # Transactional Telegram outbox + SENDING reclaim on restart
        with self.ledger.begin_immediate() as conn:
            oid = tg.enqueue_tx(conn, "P1_ERROR", "Test Alert", "Body", dedup_key="k1")
            conn.execute("UPDATE telegram_outbox SET delivery_state = 'SENDING' WHERE notification_id = ?", (oid,))

        tg_restarted = TelegramAlertDispatcher(mock_mode=False, outbox_path=None, ledger=self.ledger)
        summary = tg_restarted.outbox_summary()
        self.assertEqual(summary["pending_retry"], 1)

    def test_8_calendar_and_bar_completeness(self):
        # Official calendar overrides
        USMarketCalendar.update_exchange_calendar([{"date": "2026-07-02", "open": "09:30", "close": "13:00"}])
        bounds = USMarketCalendar.get_session_bounds_et(datetime(2026, 7, 2).date())
        self.assertIsNotNone(bounds)
        self.assertEqual(bounds[1].hour, 13)

        # Bar completeness validation
        bars = _make_bars(5)
        ok, reasons = TimeframeBarPipeline.validate_bar_completeness(bars, "1Day", expected_feed="iex", now_utc=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertTrue(ok, reasons)

        # Duplicate timestamp rejected
        dup_bars = bars + [bars[-1]]
        ok_dup, reasons_dup = TimeframeBarPipeline.validate_bar_completeness(dup_bars, "1Day")
        self.assertFalse(ok_dup)
        self.assertTrue(any("DUPLICATE_TIMESTAMP" in r for r in reasons_dup))

    def test_9_strategy_sector_review_competition_qualification_and_api(self):
        bars = _make_bars(100, start_price=100.0, step=0.3)

        # 9a. Without CortexRuntime, AI review must be REVIEW_BLOCKED (never fabricated from SAIG!)
        mgr_no_ai = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=None)
        rev_blocked = mgr_no_ai.run_independent_specialist_review("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertEqual(rev_blocked["review_status"], "REVIEW_BLOCKED")
        self.assertTrue(rev_blocked["blocked"])

        # 9b. With CortexRuntime(mock_mode=True), Proponent & Critic run independently and tag MOCK_ONLY
        cortex = CortexRuntime(mock_mode=True)
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=cortex)
        rev = mgr.run_independent_specialist_review("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertEqual(rev["review_status"], "MOCK_ONLY")
        self.assertTrue(rev["is_mock_only"])
        self.assertEqual(len(rev["reviews"]), 2)
        self.assertIn("disagreement_preserved", rev)

        comp = mgr.evaluate_competition(bars)
        self.assertGreaterEqual(len(comp["rankings"]), 1)

        # Qualification & Deployment are separate: deploy_to_paper refuses non-qualified strategy
        with self.assertRaises(ValueError):
            mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM", operator="tester", deploy_env="DEPLOYED_PAPER", readiness_ok=True, durable_storage_ok=True)

        # Illegal lifecycle transition rejected
        with self.assertRaises(ValueError):
            mgr.transition_strategy("AUTO_EMA_TREND_MOMENTUM", StrategyLifecycle.PROMOTION_ELIGIBLE, actor="tester")

        qual = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertIn("qualified", qual)
        self.assertIn("failed_gates", qual)
        self.assertIn("gates", qual)

        # API routes check
        from sukoon.api.main import app
        client = TestClient(app)
        resp_dl = client.get("/api/v1/system/telegram/dead-letters")
        self.assertEqual(resp_dl.status_code, 200)
        resp_exp = client.get("/api/v1/evolution/experiments")
        self.assertEqual(resp_exp.status_code, 200)
        self.assertIn("total_trials", resp_exp.json())


if __name__ == "__main__":
    unittest.main()

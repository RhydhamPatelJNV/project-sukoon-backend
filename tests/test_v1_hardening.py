import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from starlette.testclient import TestClient

from sukoon.api.main import app, paper_portfolio, state_mgr
from sukoon.core.events import EventEnvelope, EventType
from sukoon.core.ledger import EventLedger
from sukoon.data.market_data import TimeframeBarPipeline
from sukoon.data.quality import DataQualityEngine
from sukoon.evolution.strategy_manager import DynamicStrategy, StrategyEvolutionManager, StrategyFactor, StrategyLifecycle
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.guardian.models import GuardianPolicy
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.models import Order, OrderAction, OrderType
from sukoon.research.backtest import BacktestEngine


class _FakeBroker:
    is_configured = True

    def __init__(self, bars):
        self._bars = bars

    def get_latest_bars(self, symbol, days=30, timeframe="1Day", limit=1000):
        return self._bars


class TestGuardianHardening(unittest.TestCase):
    def setUp(self):
        self.guardian = SukoonGuardianEngine()

    def test_stricter_policy_reconciliation_and_conflicts(self):
        p = self.guardian.policy
        self.assertEqual(p.max_drawdown_pct, 0.05)
        self.assertEqual(p.max_order_notional, 10000.0)
        self.assertEqual(p.quote_freshness_seconds, 5.0)
        self.assertGreaterEqual(len(p.conflict_flags), 3)

    def test_hmac_order_fingerprint_tamper_and_replay_blocked(self):
        order = Order.create(
            strategy_id="s1",
            strategy_version="1.0",
            symbol="SPY",
            action=OrderAction.BUY,
            quantity=10,
            order_type=OrderType.LIMIT,
            limit_price=500.0,
            environment="PAPER",
        )
        dec = self.guardian.evaluate_order(
            order=order,
            current_cash=50000.0,
            portfolio_equity=100000.0,
            current_position_qty=0,
            latest_quote_age_seconds=1.0,
            is_reconciled=True,
            intraday_loss_pct=0.0,
            trailing_drawdown_pct=0.0,
        )
        self.assertTrue(dec.approved)

        # Tamper order quantity after approval -> must fail verification
        tampered = Order.create(
            strategy_id="s1",
            strategy_version="1.0",
            symbol="SPY",
            action=OrderAction.BUY,
            quantity=15,
            order_type=OrderType.LIMIT,
            limit_price=500.0,
            environment="PAPER",
        )
        tampered.order_id = order.order_id
        ok_tamper, msg_tamper = self.guardian.verify_decision_token(tampered, dec)
        self.assertFalse(ok_tamper)
        self.assertIn("fingerprint mismatch", msg_tamper.lower())

        # Valid verification succeeds once, then replay is blocked
        ok1, _ = self.guardian.verify_decision_token(order, dec)
        self.assertTrue(ok1)
        ok2, msg2 = self.guardian.verify_decision_token(order, dec)
        self.assertFalse(ok2)
        self.assertIn("replay", msg2.lower())


class TestAPISecurityControls(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        state_mgr.clear_safe_mode()
        state_mgr.resume()
        self._orig_key = os.environ.get("SUKOON_OPERATOR_API_KEY")
        os.environ["SUKOON_OPERATOR_API_KEY"] = "test-operator-secret-key-32bytes"

    def tearDown(self):
        if self._orig_key is None:
            os.environ.pop("SUKOON_OPERATOR_API_KEY", None)
        else:
            os.environ["SUKOON_OPERATOR_API_KEY"] = self._orig_key

    def test_sensitive_routes_require_operator_auth(self):
        # Anonymous -> 401
        r_anon = self.client.post("/api/v1/system/pause", json={"reason": "test", "authorized_by": "anon"})
        self.assertEqual(r_anon.status_code, 401)

        # Wrong key -> 403
        r_bad = self.client.post(
            "/api/v1/system/pause",
            json={"reason": "test", "authorized_by": "bad"},
            headers={"X-Sukoon-Operator-Key": "wrong-key"},
        )
        self.assertEqual(r_bad.status_code, 403)

        # Valid key -> 200
        r_ok = self.client.post(
            "/api/v1/system/pause",
            json={"reason": "test", "authorized_by": "admin"},
            headers={"X-Sukoon-Operator-Key": "test-operator-secret-key-32bytes"},
        )
        self.assertEqual(r_ok.status_code, 200)
        state_mgr.resume()


class TestTimeframeBarPipeline(unittest.TestCase):
    def test_excludes_incomplete_candle_and_aggregates_cleanly(self):
        now = datetime(2026, 11, 20, 15, 0, 30, tzinfo=timezone.utc)
        bars = [
            {"open": 100.0, "high": 101.0, "low": 99.5, "close": 100.5, "volume": 1000, "timestamp_utc": "2026-11-20T14:56:00+00:00"},
            {"open": 100.5, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 1200, "timestamp_utc": "2026-11-20T14:57:00+00:00"},
            # Duplicate timestamp should be deduplicated
            {"open": 100.5, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 1200, "timestamp_utc": "2026-11-20T14:57:00+00:00"},
            {"open": 101.5, "high": 102.5, "low": 101.0, "close": 102.0, "volume": 900, "timestamp_utc": "2026-11-20T14:58:00+00:00"},
            {"open": 102.0, "high": 103.0, "low": 101.5, "close": 102.5, "volume": 1100, "timestamp_utc": "2026-11-20T14:59:00+00:00"},
            # Incomplete forming candle (15:00:00 + 60s = 15:01:00 > 15:00:30)
            {"open": 102.5, "high": 105.0, "low": 102.0, "close": 104.0, "volume": 500, "timestamp_utc": "2026-11-20T15:00:00+00:00"},
        ]
        dq = DataQualityEngine()
        pipe = TimeframeBarPipeline(quality_engine=dq)
        broker = _FakeBroker(bars)

        completed_1m = pipe.get_completed_bars(broker, "SPY", timeframe="1Min", now_utc=now)
        self.assertEqual(len(completed_1m), 4)
        self.assertEqual(dq.bars_validated_count, 4)

        completed_2m = pipe.get_completed_bars(broker, "SPY", timeframe="2Min", now_utc=now)
        self.assertEqual(len(completed_2m), 2)
        self.assertEqual(completed_2m[0]["volume"], 2200)


class TestIncubationAndBacktestIntegrity(unittest.TestCase):
    def test_requires_both_seven_days_and_twenty_trades(self):
        mgr = StrategyEvolutionManager(persistence_path=None)
        # 25 winning trades on day 0 -> MUST remain INCUBATING because < 7 days
        strat_new = DynamicStrategy(
            strategy_id="TEST_NEW_STRAT",
            name="Test New",
            hypothesis="Test",
            factor_type=StrategyFactor.MOMENTUM,
            universe=["SPY"],
            timeframe="1Day",
            parameters={"fast_period": 9, "slow_period": 21, "take_profit_pct": 2.2, "stop_loss_pct": 1.2},
            created_at_utc=datetime.now(timezone.utc).isoformat(),
            total_trades=25,
            winning_trades=20,
            losing_trades=5,
            win_rate=80.0,
            trade_returns=[0.02] * 20 + [-0.01] * 5,
        )
        mgr.strategies[strat_new.strategy_id] = strat_new
        mgr.evaluate_strategy_confidence(strat_new)
        self.assertEqual(strat_new.lifecycle, StrategyLifecycle.INCUBATING)

        # 8 days old but only 5 trades -> MUST remain INCUBATING because < 20 trades
        strat_old_few = DynamicStrategy(
            strategy_id="TEST_OLD_FEW",
            name="Test Old Few",
            hypothesis="Test",
            factor_type=StrategyFactor.MOMENTUM,
            universe=["SPY"],
            timeframe="1Day",
            parameters={"fast_period": 9, "slow_period": 21, "take_profit_pct": 2.2, "stop_loss_pct": 1.2},
            created_at_utc=(datetime.now(timezone.utc) - timedelta(days=8)).isoformat(),
            total_trades=5,
            winning_trades=5,
            losing_trades=0,
            win_rate=100.0,
            trade_returns=[0.02] * 5,
        )
        mgr.strategies[strat_old_few.strategy_id] = strat_old_few
        mgr.evaluate_strategy_confidence(strat_old_few)
        self.assertEqual(strat_old_few.lifecycle, StrategyLifecycle.INCUBATING)

        # 8 days old AND 30 interleaved trades -> eligible to graduate
        strat_ready = DynamicStrategy(
            strategy_id="TEST_READY",
            name="Test Ready",
            hypothesis="Test",
            factor_type=StrategyFactor.MOMENTUM,
            universe=["SPY", "QQQ", "AAPL"],
            timeframe="1Day",
            parameters={"fast_period": 9, "slow_period": 21, "take_profit_pct": 2.2, "stop_loss_pct": 1.2},
            created_at_utc=(datetime.now(timezone.utc) - timedelta(days=8)).isoformat(),
            total_trades=60,
            winning_trades=40,
            losing_trades=20,
            win_rate=66.7,
            sharpe_ratio=2.1,
            trade_returns=[0.02, 0.02, -0.01] * 20,
            periodic_returns=[0.02, 0.02, -0.01] * 20,
        )
        mgr.strategies[strat_ready.strategy_id] = strat_ready
        mgr.evaluate_strategy_confidence(strat_ready)
        self.assertEqual(strat_ready.lifecycle, StrategyLifecycle.CONFIDENT_ACTIVE)

    def test_saig_flags_missing_empirical_returns(self):
        mgr = StrategyEvolutionManager(persistence_path=None)
        verdict = mgr.audit_strategy("AUTO_EMA_TREND_MOMENTUM")
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R03", roles)


class TestLedgerIntegrityAndTelegramCooldown(unittest.TestCase):
    def test_ledger_integrity_and_backup_restore(self):
        tmp_dir = tempfile.mkdtemp()
        db_path = os.path.join(tmp_dir, "ledger.db")
        bak_path = os.path.join(tmp_dir, "ledger_backup.db")
        try:
            ledger = EventLedger(db_path=db_path)
            ledger.append(EventEnvelope.create(event_type=EventType.ORDER_SUBMITTED, source="test", payload={"order_id": "o1"}, environment="PAPER"))
            ledger.append(EventEnvelope.create(event_type=EventType.ORDER_FILLED, source="test", payload={"order_id": "o1", "qty": 5}, environment="PAPER"))

            res = ledger.verify_integrity()
            self.assertTrue(res["intact"])
            self.assertEqual(res["total_events"], 2)

            bak = ledger.create_backup(bak_path)
            self.assertTrue(bak["integrity"]["intact"])
            self.assertEqual(bak["integrity"]["total_events"], 2)

            # Tamper payload directly in backup DB -> verify_backup detects tampering
            conn = sqlite3.connect(bak_path)
            conn.execute("UPDATE event_ledger SET payload_json = '{\"tampered\": true}' WHERE sequence_id = 1")
            conn.commit()
            conn.close()

            tampered_res = EventLedger.verify_backup(bak_path)
            self.assertFalse(tampered_res["intact"])
            self.assertEqual(len(tampered_res["corrupted_event_ids"]), 1)
        finally:
            for p in (db_path, bak_path):
                if os.path.exists(p):
                    os.remove(p)
            if os.path.exists(tmp_dir):
                os.rmdir(tmp_dir)

    def test_telegram_alert_storm_suppression(self):
        tg = TelegramAlertDispatcher(mock_mode=True)
        m1 = tg.dispatch("INFO", "Ping", "First", alert_key="dup_key", cooldown_seconds=60.0)
        m2 = tg.dispatch("INFO", "Ping", "Second", alert_key="dup_key", cooldown_seconds=60.0)
        self.assertTrue(m1.telegram_dispatched)
        self.assertFalse(m2.telegram_dispatched)
        self.assertEqual(tg.delivered_count, 1)
        self.assertEqual(tg.suppressed_count, 1)


if __name__ == "__main__":
    unittest.main()

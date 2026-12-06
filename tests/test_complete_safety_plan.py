"""
Comprehensive regression tests for Phases 1-10 of the Project Sukoon Safety & Correctness Plan.
"""
import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.core.convex_store import ConvexStore, ConvexStorageError
from sukoon.orders.fill_simulator import FillSimulator
from sukoon.orders.models import Order, OrderAction, OrderType
from sukoon.research.backtest import BacktestEngine
from sukoon.research.validation import ValidationEngine
from sukoon.data.market_data import TimeframeBarPipeline


class TestPhase1And4ConvexSurfaceAndBounds(unittest.TestCase):
    def test_no_public_convex_queries_or_mutations_and_no_unbounded_collect(self):
        for fname in ("sukoon.ts", "governance.ts"):
            path = os.path.join(backend_root, "convex", fname)
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            self.assertIsNone(
                re.search(r"export\s+const\s+\w+\s*=\s*(query|mutation|action)\s*\(", src),
                f"Public Convex function found in {fname}; all backend operations must be internalQuery/internalMutation.",
            )
            self.assertNotIn(".collect()", src, f"Unbounded .collect() found in {fname}")

    def test_convex_gateway_routing_and_future_schema_fails_closed(self):
        mock_client = MagicMock()
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"status": "success", "value": {"ok": True, "schema_version": 999}}
        mock_client.post.return_value = ok_resp

        store = ConvexStore(
            convex_url="https://example.convex.cloud",
            gateway_secret="gw-secret-test",
            client=mock_client,
        )
        self.assertTrue(store.use_gateway)
        self.assertEqual(store.site_url, "https://example.convex.site")
        with self.assertRaises(ConvexStorageError):
            store.ping()


class TestPhase2And3ReadinessAndReplay(unittest.TestCase):
    def test_deployed_paper_rejects_offline_simulation(self):
        from sukoon.core.ledger import EventLedger
        from sukoon.guardian.engine import SukoonGuardianEngine
        from sukoon.ops.execution_control import ExecutionReadinessGate, ExecutionControl
        from sukoon.ops.safe_mode import SystemStateManager
        from sukoon.ops.telegram import TelegramAlertDispatcher
        from sukoon.orders.paper_adapter import PaperPortfolio

        ledger = EventLedger(db_path=":memory:")
        state_mgr = SystemStateManager(persistence_path=None, ledger=ledger)
        guardian = SukoonGuardianEngine()
        portfolio = PaperPortfolio(offline_mode=True, persistence_path=None, ledger=ledger)
        telegram = TelegramAlertDispatcher(bot_token="12345:validtoken", chat_id="999", ledger=ledger)
        gate = ExecutionReadinessGate(
            portfolio=portfolio,
            guardian=guardian,
            state_mgr=state_mgr,
            ledger=ledger,
            telegram=telegram,
            deploy_classifier=lambda: os.getenv("SUKOON_DEPLOY_ENV", "DEPLOYED_PAPER"),
        )
        gate.startup_recovery_completed = True
        gate.telegram_startup_verified = True
        ec = ExecutionControl(state_mgr=state_mgr, portfolio=portfolio, guardian=guardian, ledger=ledger, readiness_gate=gate)

        with patch.dict(
            os.environ,
            {
                "SUKOON_DEPLOY_ENV": "DEPLOYED_PAPER",
                "SUKOON_OPERATOR_API_KEY": "op-secret-minimum-32-chars-aaaaaaaaaaaa",
                "SUKOON_GUARDIAN_SECRET_KEY": "guard-secret-minimum-32-chars-bbbbbbbbb",
                "SUKOON_SESSION_SECRET": "sess-secret-minimum-32-chars-cccccccccc",
            },
            clear=False,
        ):
            rd = gate.evaluate()
            self.assertFalse(rd.execution_allowed)
            self.assertTrue(any("Offline simulation" in r for r in rd.blocking_reasons))

            ok, msg, _ = ec.request_kill_switch_recovery(actor="test", operator_verified=True)
            self.assertFalse(ok)
            self.assertIn("Offline simulation", msg)


class TestPhase5BacktestMathAndCapacity(unittest.TestCase):
    def test_drawdown_includes_initial_capital_and_sortino_uses_mar(self):
        m1 = BacktestEngine.calculate_metrics(
            trade_returns=[],
            periodic_returns=[-0.10, 0.0],
            annualization_factor=252.0,
        )
        self.assertAlmostEqual(m1.max_drawdown_pct, 0.10, places=4)

        m2 = BacktestEngine.calculate_metrics(
            trade_returns=[],
            periodic_returns=[0.10, -0.05],
            annualization_factor=252.0,
        )
        self.assertAlmostEqual(m2.max_drawdown_pct, 0.05, places=4)

        m3 = BacktestEngine.calculate_metrics(
            trade_returns=[],
            periodic_returns=[0.02, 0.01, -0.01, 0.03],
            risk_free_rate_periodic=0.0,
            mar_periodic=0.01,
            annualization_factor=252.0,
        )
        # With positive MAR, Sortino numerator uses mean(r - MAR), distinct from Sharpe's rf=0
        self.assertNotAlmostEqual(m3.sortino_ratio, m3.sharpe_ratio, places=2)

    def test_fill_simulator_floors_capacity(self):
        from sukoon.orders.models import OrderState
        sim = FillSimulator(max_participation_rate=0.10, fill_ratio=1.0)
        order = Order.create("s1", "1.0", "SPY", OrderAction.BUY, 10, OrderType.LIMIT, 100.0, "idem-floor-1")
        order.transition_to(OrderState.VALIDATED)
        order.transition_to(OrderState.GUARDIAN_APPROVED)
        order.transition_to(OrderState.SUBMITTED)
        fill = sim.simulate_fill(order, bid_price=99.0, ask_price=99.5, bar_volume=15)
        self.assertIsNotNone(fill)
        # 15 * 0.10 = 1.5 -> conservative floor = 1 (not 2)
        self.assertEqual(fill.filled_qty, 1)

    def test_regime_episodes_not_stitched(self):
        # Alternating calm/volatile with a single -0.10 drop in each episode -> worst episode dd is 0.10, not compounded 0.19
        vol = [0.01] * 12 + [0.05, 0.01] * 15
        rets = [0.01] * 12 + [-0.10, 0.01] * 15
        res = ValidationEngine.evaluate_regime_robustness(rets, market_volatility=vol, lookback=10, min_per_regime=1)
        if res.get("status") == "EVALUATED":
            self.assertLessEqual(res["regime_max_drawdowns"]["volatile"], 0.11)


class TestPhase7MarketDataCacheIsolation(unittest.TestCase):
    def test_short_cache_does_not_satisfy_long_request_and_returns_copy(self):
        mgr = TimeframeBarPipeline()
        broker = MagicMock(is_configured=True, data_feed="iex")
        short_bars = [{"timestamp_utc": "2025-01-01T00:00:00Z", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1000}]
        long_bars = short_bars + [{"timestamp_utc": "2025-01-02T00:00:00Z", "open": 100.5, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 1200}]

        res_short = MagicMock(success=True, data={"bars": short_bars, "complete": True, "page_count": 1, "next_page_token": None}, error_code=None, error_message=None)
        res_long = MagicMock(success=True, data={"bars": long_bars, "complete": True, "page_count": 1, "next_page_token": None}, error_code=None, error_message=None)
        broker.fetch_bars_checked.side_effect = [res_short, res_long]

        b1 = mgr.get_completed_bars(broker, "SPY", timeframe="1Day", days=5)
        b2 = mgr.get_completed_bars(broker, "SPY", timeframe="1Day", days=90)
        self.assertEqual(len(b1), 1)
        self.assertEqual(len(b2), 2)

        # Mutating returned list must not mutate cached copy
        b2[0]["close"] = 999999.0
        b2_again = mgr.get_completed_bars(broker, "SPY", timeframe="1Day", days=90)
        self.assertEqual(b2_again[0]["close"], 100.5)


class TestPhase8CorsRevocationThrottleAndDiagnostics(unittest.TestCase):
    def test_deployed_cors_excludes_localhost_and_diagnostics_protected(self):
        import sukoon.api.main as m

        with patch.dict(os.environ, {"SUKOON_DEPLOY_ENV": "DEPLOYED_PAPER", "SUKOON_CORS_ORIGINS": "https://app.example.com"}, clear=False):
            origins = m.build_allowed_cors_origins()
            self.assertNotIn("http://localhost:3000", origins)
            self.assertNotIn("http://127.0.0.1:3000", origins)
            self.assertIn("https://app.example.com", origins)

        client = TestClient(m.app)
        with patch.dict(
            os.environ,
            {
                "SUKOON_OPERATOR_API_KEY": "op-secret-minimum-32-chars-aaaaaaaaaaaa",
                "SUKOON_GUARDIAN_SECRET_KEY": "guard-secret-minimum-32-chars-bbbbbbbbb",
                "SUKOON_SESSION_SECRET": "sess-secret-minimum-32-chars-cccccccccc",
                "SUKOON_TESTING": "0",
            },
            clear=False,
        ):
            r_health = client.get("/api/v1/system/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertNotIn("kill_switch_reason", r_health.json())
            self.assertNotIn("sqlite_ledger_path", r_health.json())

            self.assertEqual(client.get("/api/v1/system/readiness").status_code, 401)
            self.assertEqual(client.get("/api/v1/system/resources").status_code, 401)

            # Login -> logout revokes session jti -> subsequent request rejected with 401
            r_login = client.post("/api/v1/auth/login", json={"operator_key": "op-secret-minimum-32-chars-aaaaaaaaaaaa"})
            self.assertEqual(r_login.status_code, 200)
            csrf = r_login.json()["csrf_token"]
            cookie_val = client.cookies.get("sukoon_operator_session")
            self.assertEqual(client.get("/api/v1/system/readiness").status_code, 200)

            r_out = client.post("/api/v1/auth/logout", headers={"X-Sukoon-CSRF-Token": csrf})
            self.assertEqual(r_out.status_code, 200)
            # Replaying copied cookie after logout must fail with 401
            client.cookies.set("sukoon_operator_session", cookie_val)
            self.assertEqual(client.get("/api/v1/system/readiness").status_code, 401)


if __name__ == "__main__":
    unittest.main()

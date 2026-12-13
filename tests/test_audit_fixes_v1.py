import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from sukoon.core.ledger import EventLedger
from sukoon.cortex.schemas import (
    AgentStatus,
    CalibrationStatus,
    Finding,
    FindingKind,
    FindingSeverity,
    Recommendation,
    RecommendationAction,
    Uncertainty,
    UniversalAgentOutput,
)
from sukoon.evolution.strategy_manager import (
    DynamicStrategy,
    StrategyEvolutionManager,
    StrategyFactor,
    StrategyLifecycle,
)
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.autonomous_trader import AutonomousTrader, DeployedStrategy
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.backtest import BacktestEngine, split_chronological_bars


def _make_qualifiable_bars(n: int = 960, start_price: float = 100.0):
    import math
    base = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
    bars = []
    px = start_price
    for i in range(n):
        delta = 0.6 * math.sin(2 * math.pi * (i % 24) / 24.0) + 0.45
        o = round(px, 4)
        c = round(max(10.0, px + delta), 4)
        h = round(max(o, c) + 0.3, 4)
        l = round(min(o, c) - 0.3, 4)
        bars.append({
            "timestamp_utc": (base + timedelta(days=i)).isoformat(),
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 500000,
        })
        px = c
    return bars


def _seed_candidate_trials(mgr, strategy_id: str, base_params: dict, count: int = 20):
    idx = 0
    for f in (3, 4, 5, 6, 7):
        for s in (11, 13, 15, 17):
            p = dict(base_params)
            p["fast_period"] = f
            p["slow_period"] = s
            mgr.experiment_registry.record_trial(
                experiment_id=f"exp-seed-{strategy_id}-{idx}",
                strategy_id=strategy_id,
                strategy_family="MOMENTUM",
                symbol_universe=["SPY"],
                parameters=p,
                sample_count=576,
                observed_sharpe=1.2,
                deflated_sharpe_p_value=0.05,
                passed_validation=(f == base_params["fast_period"] and s == base_params["slow_period"]),
                data_window="train_val",
            )
            idx += 1
            if idx >= count:
                return


def _make_bars(n: int = 240, start_price: float = 100.0, step: float = 0.45):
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


def _make_live_rt(prop_verdict: str = "APPROVE", crit_verdict: str = "PASS"):
    rt = MagicMock()
    rt.is_available = True
    rt.is_test_mock = False

    def _exec(card, task_id, inp):
        is_crit = card.role_id == "G15-R01"
        payload = {
            "role": "CRITIC" if is_crit else "PROPONENT",
            "strategy_version": inp.get("strategy_version", "1.0.0"),
            "verdict": crit_verdict if is_crit else prop_verdict,
            "rationale": "Typed review verdict.",
            "evidence_refs": ["holdout_bt"],
            "counterevidence": [],
            "uncertainty": "Bounded",
            "limitations": ["Paper only"],
            "model_runtime_id": "groq-cloud",
            "model_id": "qwen/qwen3.8-27b",
            "request_id": task_id,
            "timestamp_utc": "2026-01-01T00:00:00Z",
        }
        return UniversalAgentOutput(
            agent_id=card.role_id, task_id=task_id, status=AgentStatus.COMPLETED,
            started_at_utc="2026-01-01T00:00:00Z", completed_at_utc="2026-01-01T00:00:01Z",
            findings=[Finding(claim=json.dumps(payload), kind=FindingKind.OBSERVATION, severity=FindingSeverity.INFO)],
            uncertainty=Uncertainty(description="Live LLM", calibration_status=CalibrationStatus.NOT_CALIBRATED),
            recommendation=Recommendation(action=RecommendationAction.NONE, rationale="ok"),
            model_runtime_id="groq-cloud", model_id="qwen/qwen3.8-27b",
        )

    rt.execute_specialist_task.side_effect = _exec
    return rt


class TestAuditFixesV1(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "audit_fixes.db")
        self.ledger = EventLedger(db_path=self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_1_api_deploy_route_rejects_demo_and_unverified_storage(self):
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger)
        with self.assertRaises(TypeError):
            mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM")  # type: ignore[call-arg]

        from sukoon.api.main import app, strategy_evolution_mgr
        client = TestClient(app)
        with patch("sukoon.api.main.get_deployment_classification", return_value="DEMO_EPHEMERAL"):
            r1 = client.post("/api/v1/evolution/strategy/AUTO_EMA_TREND_MOMENTUM/deploy-paper")
            self.assertEqual(r1.status_code, 409)
            self.assertIn("DEMO_EPHEMERAL", str(r1.json()))

        with patch.dict(os.environ, {
            "SUKOON_OPERATOR_API_KEY": "test-operator-key-at-least-32-characters-long",
            "SUKOON_GUARDIAN_SECRET_KEY": "test-guardian-key-at-least-32-characters-long",
        }):
            with patch("sukoon.api.main.get_deployment_classification", return_value="DEPLOYED_PAPER"):
                r2 = client.post(
                    "/api/v1/evolution/strategy/AUTO_EMA_TREND_MOMENTUM/deploy-paper",
                    headers={"X-Sukoon-Operator-Key": "test-operator-key-at-least-32-characters-long"},
                )
                self.assertEqual(r2.status_code, 409)
        self.assertNotEqual(strategy_evolution_mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].lifecycle, StrategyLifecycle.PAPER_ACTIVE)

    def test_2_deployed_paper_with_no_deployments_runs_zero_strategies(self):
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger)
        # Ensure mgr has runnable INCUBATING strategies, yet DEPLOYED_PAPER has 0 deployments
        self.assertGreaterEqual(len(mgr.get_runnable_strategies()), 1)

        trader = AutonomousTrader(
            portfolio=port, guardian=guardian, ledger=self.ledger, evolution_mgr=mgr,
            deploy_classifier=lambda: "DEPLOYED_PAPER",
        )
        trader.weekend_replay_mode = True
        trader.fetch_market_quotes = MagicMock(return_value={
            "SPY": {"symbol": "SPY", "bid": 100.0, "ask": 100.1, "mid": 100.05, "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex"}
        })
        trader.bar_pipeline.get_completed_bars = MagicMock(return_value=_make_bars(40))
        with patch(
            "sukoon.ops.autonomous_trader.USMarketCalendar.current_status",
            return_value={"market_phase": "REGULAR_MARKET_OPEN", "is_regular_market_open": True, "indian_standard_time": "", "us_eastern_time": ""},
        ):
            asyncio.run(trader.run_scan_cycle())
        self.assertIsNone(trader.last_signal)
        self.assertEqual(len(port.orders), 0)

    def test_3_paper_active_only_via_deployed_strategy_and_end_to_end_order(self):
        bars = _make_qualifiable_bars(960, start_price=100.0)
        vols = [0.005 + (i % 5) * 0.005 for i in range(176)]
        live_rt = _make_live_rt("APPROVE", "PASS")
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=live_rt)
        strat = mgr.strategies["AUTO_EMA_TREND_MOMENTUM"]
        strat.version = "2.1.0"
        strat.parameters = {"fast_period": 5, "slow_period": 15, "rsi_min": 30.0, "rsi_max": 95.0, "take_profit_pct": 5.0, "stop_loss_pct": 3.0}
        strat.universe = ["SPY"]
        strat.timeframe = "1Day"
        mgr.save_to_disk()
        _seed_candidate_trials(mgr, "AUTO_EMA_TREND_MOMENTUM", strat.parameters, count=20)

        qual = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars, market_volatility=vols)
        self.assertTrue(qual["qualified"], qual)
        self.assertEqual(qual["gates"]["cscv_pbo"]["candidate_count"], 20)
        self.assertEqual(qual["gates"]["cscv_pbo"]["block_count"], 8)
        self.assertLessEqual(qual["gates"]["cscv_pbo"]["pbo"], 0.20)
        dep = mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM", operator="owner", deploy_env="DEPLOYED_PAPER", readiness_ok=True, durable_storage_ok=True)
        self.assertEqual(dep["strategy_version"], "2.1.0")

        # 3a. Verified DeployedStrategy executes and creates order with exact frozen version
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        state_mgr = SystemStateManager(persistence_path=None, ledger=self.ledger)
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=self.ledger)
        gate = ExecutionReadinessGate(state_mgr, port, guardian, self.ledger, tg, lambda: "LOCAL_DEVELOPMENT")
        ctrl = ExecutionControl(state_mgr, port, guardian, self.ledger, gate)
        ctrl.run_startup_recovery()

        trader = AutonomousTrader(
            portfolio=port, guardian=guardian, ledger=self.ledger, evolution_mgr=mgr,
            execution_control=ctrl, deploy_classifier=lambda: "DEPLOYED_PAPER",
        )
        trader.set_monitor_state("RUNNING", "tester", "Enable monitor for scan test")
        trader.weekend_replay_mode = True
        scan_bars = _make_bars(60, start_price=100.0, step=0.45)
        trader.bar_pipeline.get_completed_bars = MagicMock(return_value=scan_bars)
        px = scan_bars[-1]["close"]
        trader.fetch_market_quotes = MagicMock(return_value={
            "SPY": {"symbol": "SPY", "bid": px - 0.05, "ask": px + 0.05, "mid": px, "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex", "source_adapter": "alpaca_market_data"}
        })
        with patch(
            "sukoon.ops.autonomous_trader.USMarketCalendar.current_status",
            return_value={"market_phase": "REGULAR_MARKET_OPEN", "is_regular_market_open": True, "indian_standard_time": "", "us_eastern_time": ""},
        ):
            asyncio.run(trader.run_scan_cycle())
        self.assertIsNotNone(trader.last_signal)
        self.assertEqual(trader.last_signal["action"], "BUY")
        self.assertEqual(len(port.orders), 1)
        created_order = next(iter(port.orders.values()))
        self.assertEqual(created_order.strategy_version, "2.1.0")

        # 3b. Arbitrary in-memory DynamicStrategy with PAPER_ACTIVE cannot enter order loop
        ledger2 = EventLedger(db_path=os.path.join(self.tmpdir.name, "isolated_fake_pa.db"))
        mgr2 = StrategyEvolutionManager(persistence_path=None, ledger=ledger2)
        for s in mgr2.strategies.values():
            s.lifecycle = StrategyLifecycle.PAUSED
        mgr2.strategies["FAKE_PA"] = DynamicStrategy(
            strategy_id="FAKE_PA", name="Fake", hypothesis="Fake", factor_type=StrategyFactor.MOMENTUM,
            universe=["SPY"], timeframe="1Day", parameters=dict(strat.parameters),
            lifecycle=StrategyLifecycle.PAPER_ACTIVE,
        )
        port2 = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=ledger2)
        trader2 = AutonomousTrader(portfolio=port2, guardian=guardian, ledger=ledger2, evolution_mgr=mgr2, deploy_classifier=lambda: "LOCAL_DEVELOPMENT")
        trader2.weekend_replay_mode = True
        trader2.bar_pipeline.get_completed_bars = MagicMock(return_value=bars[-60:])
        trader2.fetch_market_quotes = MagicMock(return_value={"SPY": {"symbol": "SPY", "bid": px - 0.05, "ask": px + 0.05, "mid": px, "timestamp_epoch": datetime.now(timezone.utc).timestamp(), "feed": "iex"}})
        asyncio.run(trader2.run_scan_cycle())
        self.assertEqual(len(port2.orders), 0)

    def test_4_holdout_only_never_substitutes_full_history(self):
        bars_100 = _make_bars(100)  # holdout = 20 bars < 25
        live_rt = _make_live_rt("APPROVE", "PASS")
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=live_rt)
        called_lengths = []
        orig_bt = BacktestEngine.run_historical_backtest

        def _spy_bt(*args, **kwargs):
            b = kwargs.get("bars") if "bars" in kwargs else args[0]
            called_lengths.append(len(b))
            return orig_bt(*args, **kwargs)

        with patch.object(BacktestEngine, "run_historical_backtest", side_effect=_spy_bt):
            qual = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars_100)
        self.assertFalse(qual["qualified"])
        self.assertIn("INSUFFICIENT_HOLDOUT_EVIDENCE", qual["failed_gates"])
        # Must NEVER have called backtest with full 100 bars!
        self.assertNotIn(100, called_lengths)

    def test_5_binding_ai_review_verdict_matrix(self):
        bars = _make_bars(960, start_price=100.0, step=0.45)
        vols = [0.005 + (i % 5) * 0.005 for i in range(176)]
        for prop_v, crit_v, expected_ok in [
            ("APPROVE", "PASS", True),
            ("APPROVE", "CHALLENGE", False),
            ("NEEDS_REVISION", "PASS", False),
            ("NEEDS_REVISION", "CHALLENGE", False),
        ]:
            rt = _make_live_rt(prop_v, crit_v)
            l_case = EventLedger(db_path=os.path.join(self.tmpdir.name, f"case_{prop_v}_{crit_v}.db"))
            mgr = StrategyEvolutionManager(persistence_path=None, ledger=l_case, cortex_runtime=rt)
            mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters = {"fast_period": 5, "slow_period": 15, "rsi_min": 40.0, "rsi_max": 95.0, "take_profit_pct": 2.2, "stop_loss_pct": 1.2}
            mgr.save_to_disk()
            q = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars, market_volatility=vols)
            self.assertEqual(q["gates"]["independent_ai_review"]["passed"], expected_ok, f"Failed for ({prop_v}, {crit_v}): {q}")

    def test_6_persisted_payload_hash_binding_rejects_post_qual_mutation(self):
        bars = _make_qualifiable_bars(960, start_price=100.0)
        vols = [0.005 + (i % 5) * 0.005 for i in range(176)]
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=_make_live_rt("APPROVE", "PASS"))
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].universe = ["SPY"]
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters = {"fast_period": 5, "slow_period": 15, "rsi_min": 30.0, "rsi_max": 95.0, "take_profit_pct": 5.0, "stop_loss_pct": 3.0}
        mgr.save_to_disk()
        _seed_candidate_trials(mgr, "AUTO_EMA_TREND_MOMENTUM", mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters, count=20)
        qual = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars, market_volatility=vols)
        self.assertTrue(qual["qualified"], qual)

        # Mutate persisted parameters in DB after qualification -> deploy_strategy_to_paper must reject!
        with self.ledger.begin_immediate() as conn:
            row = conn.execute("SELECT payload_json FROM strategy_lifecycle_state WHERE strategy_id = 'AUTO_EMA_TREND_MOMENTUM'").fetchone()
            sp = json.loads(row[0])
            sp["parameters"]["fast_period"] = 7
            conn.execute("UPDATE strategy_lifecycle_state SET payload_json = ? WHERE strategy_id = 'AUTO_EMA_TREND_MOMENTUM'", (json.dumps(sp),))

        with self.assertRaises(ValueError):
            mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM", operator="owner", deploy_env="DEPLOYED_PAPER", readiness_ok=True, durable_storage_ok=True)

    def test_7_pause_restart_and_db_failure_safe_mode(self):
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        state_mgr = SystemStateManager(persistence_path=None, ledger=self.ledger)
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=self.ledger)
        gate = ExecutionReadinessGate(state_mgr, port, guardian, self.ledger, tg, lambda: "LOCAL_DEVELOPMENT")
        ctrl = ExecutionControl(state_mgr, port, guardian, self.ledger, gate)

        with patch.object(self.ledger, "deactivate_deployments", side_effect=RuntimeError("DB write error")):
            with self.assertRaises(RuntimeError):
                ctrl.request_pause("owner", "test")
        self.assertTrue(state_mgr.safe_mode)
        self.assertTrue(guardian.kill_switch.is_active)


if __name__ == "__main__":
    unittest.main()

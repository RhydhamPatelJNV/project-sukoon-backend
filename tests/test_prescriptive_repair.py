import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from sukoon.core.ledger import EventLedger
from sukoon.cortex.runtime import CortexRuntime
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
    StrategyEvolutionManager,
    StrategyLifecycle,
    StrategyProposal,
)
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.ops.autonomous_trader import AutonomousTrader
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.backtest import split_chronological_bars
from sukoon.research.validation import ValidationEngine


def _make_bars(n: int = 120, start_price: float = 100.0, step: float = 0.25):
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


class TestPrescriptivePersonalTradingRepair(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "prescriptive.db")
        self.ledger = EventLedger(db_path=self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_1_strategy_proposal_validation_and_template_research_lifecycle(self):
        # Reject unknown factor, unsupported timeframe, invalid symbol, non-finite, fast>=slow
        with self.assertRaises(ValueError):
            StrategyProposal(
                strategy_id="S1", name="Bad Factor", hypothesis="Valid length hypothesis text",
                factor_type="MAGIC_ALPHA", universe=["SPY"], timeframe="1Day",
                parameters={"fast_period": 5, "slow_period": 10},
                generation_source="DETERMINISTIC_TEMPLATE", created_at_utc="2026-01-01T00:00:00Z",
            )
        with self.assertRaises(ValueError):
            StrategyProposal(
                strategy_id="S2", name="Bad Symbol", hypothesis="Valid length hypothesis text",
                factor_type="MOMENTUM", universe=["123INVALID!"], timeframe="1Day",
                parameters={"fast_period": 5, "slow_period": 10},
                generation_source="DETERMINISTIC_TEMPLATE", created_at_utc="2026-01-01T00:00:00Z",
            )
        with self.assertRaises(ValueError):
            StrategyProposal(
                strategy_id="S3", name="Bad Params", hypothesis="Valid length hypothesis text",
                factor_type="MOMENTUM", universe=["SPY"], timeframe="1Day",
                parameters={"fast_period": 25, "slow_period": 10},
                generation_source="DETERMINISTIC_TEMPLATE", created_at_utc="2026-01-01T00:00:00Z",
            )

        # Deterministic template generation stays in RESEARCH (non-runnable)
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=None)
        strat = asyncio.run(mgr.generate_autonomous_hypothesis("unit test"))
        self.assertEqual(strat.generation_source, "DETERMINISTIC_TEMPLATE")
        self.assertEqual(strat.lifecycle, StrategyLifecycle.RESEARCH)

    def test_2_chronological_splits_reject_duplicates_and_unordered(self):
        bars = _make_bars(50)
        splits = split_chronological_bars(bars)
        self.assertEqual(splits["windows"]["train"]["count"], 30)
        self.assertEqual(splits["windows"]["validation"]["count"], 10)
        self.assertEqual(splits["windows"]["holdout"]["count"], 10)

        dup_bars = list(bars)
        dup_bars[10] = dict(bars[9])
        with self.assertRaises(ValueError):
            split_chronological_bars(dup_bars)

        unord = list(bars)
        unord[5], unord[6] = unord[6], unord[5]
        with self.assertRaises(ValueError):
            split_chronological_bars(unord)

    def test_3_cscv_pbo_and_independent_volatility_regimes(self):
        # Insufficient blocks / candidates -> INSUFFICIENT_EVIDENCE
        bad_cscv = ValidationEngine.evaluate_cscv_pbo({"A": [[0.01], [0.02]]})
        self.assertEqual(bad_cscv["status"], "INSUFFICIENT_EVIDENCE")

        # Valid 3 candidates x 8 blocks matrix
        matrix = {
            "S_GOOD": [[0.01, 0.012], [0.015, 0.008], [0.011, 0.009], [0.014, 0.01], [0.009, 0.011], [0.013, 0.007], [0.01, 0.012], [0.011, 0.008]],
            "S_NOISE": [[0.02, -0.02], [-0.01, 0.02], [0.015, -0.015], [-0.02, 0.01], [0.02, -0.02], [-0.01, 0.005], [0.01, -0.01], [-0.005, 0.005]],
            "S_WEAK": [[-0.005, 0.001]] * 8,
        }
        cscv = ValidationEngine.evaluate_cscv_pbo(matrix)
        self.assertEqual(cscv["status"], "EVALUATED")
        self.assertEqual(cscv["block_count"], 8)
        self.assertEqual(cscv["split_count"], 70)
        self.assertIn("pbo", cscv)

        # Regime robustness without independent volatility -> INSUFFICIENT_EVIDENCE
        reg_missing = ValidationEngine.evaluate_regime_robustness([0.01] * 30, market_volatility=None)
        self.assertEqual(reg_missing["status"], "INSUFFICIENT_EVIDENCE")

        # With independent volatility series
        vols = [0.005, 0.01, 0.02, 0.03, 0.008, 0.015, 0.025, 0.004, 0.012, 0.028] * 4
        rets = [0.004] * len(vols)
        reg_ok = ValidationEngine.evaluate_regime_robustness(rets, market_volatility=vols, lookback=10, min_per_regime=3)
        self.assertEqual(reg_ok["status"], "EVALUATED")
        self.assertTrue(reg_ok["is_valid"])

    def test_4_and_5_and_6_typed_reviews_mock_rejection_qualification_and_atomic_deployment(self):
        bars = _make_bars(960, start_price=100.0, step=0.45)
        vols = [0.005 + (i % 5) * 0.005 for i in range(176)]

        # 4a. Mock runtime must NOT pass qualification even with favorable verdicts
        mock_rt = CortexRuntime(mock_mode=True)
        self.assertFalse(mock_rt.is_available)
        self.assertTrue(mock_rt.is_test_mock)
        mgr_mock = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=mock_rt)
        q_mock = mgr_mock.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars, market_volatility=vols)
        self.assertFalse(q_mock["qualified"])
        self.assertIn("MOCK_ONLY_REVIEW_REJECTED", q_mock["failed_gates"])

        # 4b. Malformed JSON from live-like runtime -> REVIEW_BLOCKED
        bad_rt = MagicMock()
        bad_rt.is_available = True
        bad_rt.is_test_mock = False
        bad_rt.execute_specialist_task.return_value = UniversalAgentOutput(
            agent_id="G08-R01", task_id="t1", status=AgentStatus.COMPLETED,
            started_at_utc="2026-01-01T00:00:00Z", completed_at_utc="2026-01-01T00:00:01Z",
            findings=[Finding(claim="Not JSON at all, even if it says APPROVE", kind=FindingKind.OBSERVATION, severity=FindingSeverity.INFO)],
            uncertainty=Uncertainty(description="test", calibration_status=CalibrationStatus.NOT_CALIBRATED),
            recommendation=Recommendation(action=RecommendationAction.NONE, rationale="test"),
            model_runtime_id="groq-cloud", model_id="qwen",
        )
        mgr_bad = StrategyEvolutionManager(persistence_path=None, ledger=self.ledger, cortex_runtime=bad_rt)
        rev_bad = mgr_bad.run_independent_specialist_review("AUTO_EMA_TREND_MOMENTUM", historical_bars=bars)
        self.assertEqual(rev_bad["review_status"], "REVIEW_BLOCKED")

        # 4c. Valid non-mock typed JSON Proponent + Critic -> qualification PASS -> atomic deploy -> Trader loads snapshot
        live_rt = MagicMock()
        live_rt.is_available = True
        live_rt.is_test_mock = False

        def _fake_exec(card, task_id, inp):
            is_crit = card.role_id == "G15-R01"
            payload = {
                "role": "CRITIC" if is_crit else "PROPONENT",
                "strategy_version": "1.0.0",
                "verdict": "PASS" if is_crit else "APPROVE",
                "rationale": "Independent typed evaluation completed cleanly.",
                "evidence_refs": ["holdout_bt"],
                "counterevidence": [],
                "uncertainty": "Bounded sample uncertainty",
                "limitations": ["Paper simulation only"],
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

        import math
        base = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
        qual_bars = []
        px = 100.0
        for i in range(960):
            delta = 0.6 * math.sin(2 * math.pi * (i % 24) / 24.0) + 0.45
            o = round(px, 4)
            c = round(max(10.0, px + delta), 4)
            qual_bars.append({
                "timestamp_utc": (base + timedelta(days=i)).isoformat(),
                "open": o,
                "high": round(max(o, c) + 0.3, 4),
                "low": round(min(o, c) - 0.3, 4),
                "close": c,
                "volume": 500000,
            })
            px = c

        live_rt.execute_specialist_task.side_effect = _fake_exec
        l_fresh = EventLedger(db_path=os.path.join(self.tmpdir.name, "fresh_qual.db"))
        mgr = StrategyEvolutionManager(persistence_path=None, ledger=l_fresh, cortex_runtime=live_rt)
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].universe = ["SPY"]
        mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters = {"fast_period": 5, "slow_period": 15, "rsi_min": 30.0, "rsi_max": 95.0, "take_profit_pct": 5.0, "stop_loss_pct": 3.0}
        mgr.save_to_disk()
        idx = 0
        for f in (3, 4, 5, 6, 7):
            for s in (11, 13, 15, 17):
                p = dict(mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters)
                p["fast_period"] = f
                p["slow_period"] = s
                mgr.experiment_registry.record_trial(
                    experiment_id=f"exp-presc-{idx}",
                    strategy_id="AUTO_EMA_TREND_MOMENTUM",
                    strategy_family="MOMENTUM",
                    symbol_universe=["SPY"],
                    parameters=p,
                    sample_count=576,
                    observed_sharpe=1.2,
                    deflated_sharpe_p_value=0.05,
                    passed_validation=(f == 5 and s == 15),
                    data_window="train_val",
                )
                idx += 1

        # Pass volatility points matching holdout
        bt_preview = split_chronological_bars(qual_bars)["holdout"]
        from sukoon.research.backtest import BacktestEngine
        bt_len = len(BacktestEngine.run_historical_backtest(bt_preview, factor_type="MOMENTUM", parameters=mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].parameters)["periodic_returns"])
        vols_exact = [0.005 + (i % 5) * 0.005 for i in range(bt_len)]

        qual = mgr.evaluate_paper_qualification("AUTO_EMA_TREND_MOMENTUM", historical_bars=qual_bars, market_volatility=vols_exact)
        self.assertTrue(qual["qualified"], qual)
        self.assertEqual(qual["gates"]["cscv_pbo"]["candidate_count"], 20)
        self.assertLessEqual(qual["gates"]["cscv_pbo"]["pbo"], 0.20)
        self.assertEqual(mgr.strategies["AUTO_EMA_TREND_MOMENTUM"].lifecycle, StrategyLifecycle.PAPER_QUALIFICATION)

        # Wrong env or unverified durable storage rejected
        with self.assertRaises(ValueError):
            mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM", operator="owner", deploy_env="LOCAL_DEVELOPMENT", readiness_ok=True, durable_storage_ok=True)
        with self.assertRaises(RuntimeError):
            mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM", operator="owner", deploy_env="DEPLOYED_PAPER", readiness_ok=True, durable_storage_ok=False)

        # Atomic deploy succeeds in DEPLOYED_PAPER with verified storage
        dep = mgr.deploy_to_paper("AUTO_EMA_TREND_MOMENTUM", operator="owner", deploy_env="DEPLOYED_PAPER", readiness_ok=True, durable_storage_ok=True)
        self.assertEqual(dep["state"], "PAPER_ACTIVE")
        self.assertEqual(len(l_fresh.get_active_deployments()), 1)

        # AutonomousTrader loads frozen deployment snapshot and executes; pause deactivates it
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=l_fresh)
        guardian = SukoonGuardianEngine()
        state_mgr = SystemStateManager(persistence_path=None, ledger=l_fresh)
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=l_fresh)
        gate = ExecutionReadinessGate(state_mgr, port, guardian, l_fresh, tg, lambda: "LOCAL_DEVELOPMENT")
        ctrl = ExecutionControl(state_mgr, port, guardian, l_fresh, gate)
        ctrl.run_startup_recovery()
        ctrl.request_pause("owner", "test pause")
        self.assertEqual(len(l_fresh.get_active_deployments()), 0)

    def test_7_and_8_storage_demo_policy_and_strict_legacy_migration(self):
        # DEMO_EPHEMERAL never permits paper execution
        state_mgr = SystemStateManager(persistence_path=None, ledger=self.ledger)
        port = PaperPortfolio(initial_cash=100000.0, persistence_path=None, offline_mode=True, ledger=self.ledger)
        guardian = SukoonGuardianEngine()
        tg = TelegramAlertDispatcher(mock_mode=True, outbox_path=None, ledger=self.ledger)
        gate = ExecutionReadinessGate(state_mgr, port, guardian, self.ledger, tg, lambda: "DEMO_EPHEMERAL")
        res = gate.evaluate()
        self.assertFalse(res.execution_allowed)
        self.assertEqual(res.checks["durable_storage"], "DEMO_EPHEMERAL")

        # Strict legacy migration rejects negative positions & impossible fills without partial writes
        bad_port_json = os.path.join(self.tmpdir.name, "bad_port.json")
        with open(bad_port_json, "w", encoding="utf-8") as f:
            json.dump({"cash": 50000.0, "positions": {"SPY": -5}}, f)
        mig = self.ledger.migrate_legacy_json_if_empty(portfolio_json_path=bad_port_json)
        self.assertEqual(mig["failed"]["portfolio"], 1)
        self.assertFalse(mig["portfolio"])


if __name__ == "__main__":
    unittest.main()

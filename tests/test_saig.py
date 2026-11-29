import os
import tempfile
import unittest
from sukoon.research.saig import SAIGEngine, AdversarialSeverity
from sukoon.ops.safe_mode import SystemStateManager
from sukoon.data.quality import DataQualityEngine


class TestSAIGEngine(unittest.TestCase):
    def setUp(self):
        self.engine = SAIGEngine()

    def test_overfitting_attack_detected(self):
        spec = {
            "strategy_id": "TEST_OVERFIT",
            "timeframe": "5m",
            "parameters": {f"p_{i}": i for i in range(8)},
            "universe": ["SPY"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.01] * 30,
            out_of_sample_returns=[0.01] * 20
        )
        self.assertEqual(verdict.verdict, "BLOCKED")
        self.assertFalse(verdict.passed)
        self.assertGreater(verdict.critical_objections_count, 0)
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R01", roles)

    def test_look_ahead_bias_detected(self):
        spec = {
            "strategy_id": "TEST_LOOKAHEAD",
            "timeframe": "1Min",
            "higher_tf_confirmation": "close",
            "parameters": {"fast_period": 9, "slow_period": 21},
            "universe": ["SPY"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.01] * 50,
            out_of_sample_returns=[0.01] * 50
        )
        self.assertEqual(verdict.verdict, "BLOCKED")
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R02", roles)

    def test_microstructure_cost_attack_detected(self):
        spec = {
            "strategy_id": "TEST_MICROSTRUCTURE",
            "timeframe": "1m",
            "parameters": {"take_profit_pct": 0.10, "stop_loss_pct": 0.15, "fast_period": 9, "slow_period": 21},
            "universe": ["SPY"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.001] * 50,
            out_of_sample_returns=[0.001] * 50
        )
        self.assertEqual(verdict.verdict, "BLOCKED")
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R05", roles)

    def test_parameter_fragility_inversion_detected(self):
        spec = {
            "strategy_id": "TEST_INVERSION",
            "timeframe": "1m",
            "parameters": {"fast_period": 30, "slow_period": 10},
            "universe": ["SPY"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.01] * 50,
            out_of_sample_returns=[0.01] * 50
        )
        self.assertEqual(verdict.verdict, "BLOCKED")
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R09", roles)

    def test_illiquid_universe_detected(self):
        spec = {
            "strategy_id": "TEST_ILLIQUID",
            "timeframe": "1m",
            "parameters": {"fast_period": 9, "slow_period": 21},
            "universe": ["PENNY_STOCK_XYZ.PK"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.01] * 50,
            out_of_sample_returns=[0.01] * 50
        )
        self.assertEqual(verdict.verdict, "BLOCKED")
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R06", roles)

    def test_market_orders_prohibited(self):
        spec = {
            "strategy_id": "TEST_MARKET_ORDER",
            "timeframe": "1m",
            "order_type": "MARKET",
            "parameters": {"fast_period": 9, "slow_period": 21},
            "universe": ["SPY"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.01] * 50,
            out_of_sample_returns=[0.01] * 50
        )
        self.assertEqual(verdict.verdict, "BLOCKED")
        roles = [o.specialist_id for o in verdict.objections]
        self.assertIn("G15-R11", roles)

    def test_sound_strategy_candidate_passes_critical_attacks(self):
        spec = {
            "strategy_id": "AUTO_EMA_TREND_TEST",
            "hypothesis": "Dual EMA trend continuation with bounded ATR filter.",
            "timeframe": "1m",
            "parameters": {
                "fast_period": 9,
                "slow_period": 21,
                "take_profit_pct": 2.2,
                "stop_loss_pct": 1.2
            },
            "universe": ["SPY", "QQQ", "AAPL"]
        }
        verdict = self.engine.evaluate_strategy_candidate(
            strategy_spec=spec,
            in_sample_returns=[0.015, -0.008, 0.012, 0.014, -0.009] * 10,
            out_of_sample_returns=[0.012, -0.007, 0.011, 0.013, -0.008] * 10
        )
        self.assertEqual(verdict.critical_objections_count, 0)
        self.assertNotEqual(verdict.verdict, "BLOCKED")


class TestSystemStateManager(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.tmp_dir, "test_state.json")

    def tearDown(self):
        if os.path.exists(self.state_file):
            os.remove(self.state_file)
        if os.path.exists(self.tmp_dir):
            os.rmdir(self.tmp_dir)

    def test_persistence_across_instances(self):
        mgr1 = SystemStateManager(persistence_path=self.state_file)
        self.assertFalse(mgr1.is_paused)
        self.assertFalse(mgr1.safe_mode)

        mgr1.pause(reason="Unit test pause", authorized_by="tester")
        mgr1.engage_safe_mode(reason="Unit test safe mode", triggered_by="tester")

        self.assertTrue(mgr1.is_paused)
        self.assertTrue(mgr1.safe_mode)

        # Load fresh instance from the same path
        mgr2 = SystemStateManager(persistence_path=self.state_file)
        self.assertTrue(mgr2.is_paused)
        self.assertTrue(mgr2.safe_mode)
        state_dict = mgr2.to_dict()
        self.assertEqual(state_dict["pause_reason"], "Unit test pause")

        # Resume and verify
        mgr2.resume()
        self.assertFalse(mgr2.is_paused)

        mgr3 = SystemStateManager(persistence_path=self.state_file)
        self.assertFalse(mgr3.is_paused)


class TestDataQualityTelemetry(unittest.TestCase):
    def test_dynamic_validation_counting(self):
        dq = DataQualityEngine()
        initial_count = dq.quotes_validated_count

        status1, issues1 = dq.validate_quote(bid_price=550.0, ask_price=550.2, bid_size=100, ask_size=100, prev_close=549.0)
        status2, issues2 = dq.validate_quote(bid_price=480.0, ask_price=480.1, bid_size=50, ask_size=50, prev_close=479.5)

        self.assertEqual(dq.quotes_validated_count, initial_count + 2)
        summary = dq.get_report()
        self.assertEqual(summary["quotes_validated_today"], initial_count + 2)


if __name__ == "__main__":
    unittest.main()

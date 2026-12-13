import os
import sys
import time
import unittest
from unittest.mock import patch
from starlette.testclient import TestClient

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.api.main import app, execution_control, paper_portfolio, state_mgr

class TestFastApiEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        state_mgr.clear_safe_mode()
        state_mgr.resume()
        self._orig_alpaca = paper_portfolio.alpaca_broker
        paper_portfolio.alpaca_broker = None
        paper_portfolio.reset()
        execution_control.run_startup_recovery()

    def tearDown(self):
        paper_portfolio.alpaca_broker = self._orig_alpaca

    def test_health_and_readiness(self):
        res_h = self.client.get("/api/v1/system/health")
        self.assertEqual(res_h.status_code, 200)
        data_h = res_h.json()
        self.assertEqual(data_h["status"], "HEALTHY")
        self.assertEqual(data_h["environment"], "PAPER")

        res_r = self.client.get("/api/v1/system/readiness")
        self.assertEqual(res_r.status_code, 200)
        self.assertTrue(res_r.json()["ready"])

    def test_system_resources_real_ceiling(self):
        res = self.client.get("/api/v1/system/resources")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        expected_ceiling = int(os.getenv("SUKOON_RAM_CEILING_MB", "512"))
        self.assertEqual(data["cloud_ceiling_mb"], expected_ceiling)
        self.assertGreaterEqual(data["memory_headroom_pct"], 0)
        self.assertEqual(data["llama_concurrency_slots"], 1)

    def test_agents_catalog_endpoint(self):
        op_key = os.getenv("SUKOON_OPERATOR_API_KEY", "")
        headers = {"X-Sukoon-Operator-Key": op_key} if op_key else {}
        res = self.client.get("/api/v1/agents", headers=headers)
        self.assertEqual(res.status_code, 200)
        agents = res.json()
        self.assertEqual(len(agents), 100)

        # Filter by group G15
        res_g15 = self.client.get("/api/v1/agents?group_id=G15", headers=headers)
        self.assertEqual(res_g15.status_code, 200)
        self.assertEqual(len(res_g15.json()), 15)

    def test_paper_order_submission_with_guardian(self):
        # Setting a marketable limit price ($505.00) that fills against simulated market ($500.00)
        order_payload = {
            "strategy_id": "trend_spy",
            "strategy_version": "1.0.0",
            "symbol": "SPY",
            "action": "BUY",
            "quantity": 5,
            "limit_price": 505.0,
            "order_type": "LIMIT",
            "idempotency_key": "api-test-key-101"
        }
        op_key = os.getenv("SUKOON_OPERATOR_API_KEY") or os.getenv("SUKOON_API_KEY_SECRET", "")
        headers = {"X-Sukoon-Operator-Key": op_key} if op_key else {}
        mock_quote = {"SPY": {"bid": 499.9, "ask": 500.0, "mid": 499.95, "bid_size": 100, "ask_size": 100, "timestamp_epoch": time.time(), "feed": "iex", "source_adapter": "alpaca_market_data"}}
        with patch("sukoon.api.main.autonomous_trader.fetch_market_quotes", return_value=mock_quote):
            res = self.client.post("/api/v1/orders/paper-submit", json=order_payload, headers=headers)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "EXECUTED")
        self.assertTrue(data["order_id"])

        # Check portfolio endpoint (now requires operator auth)
        res_p = self.client.get("/api/v1/portfolio/paper", headers=headers)
        self.assertEqual(res_p.status_code, 200)
        p_data = res_p.json()
        self.assertEqual(p_data["positions"].get("SPY"), 5)

if __name__ == "__main__":
    unittest.main()

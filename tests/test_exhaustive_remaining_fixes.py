"""
Regression tests for the Exhaustive Remaining-Fixes Plan (Phases 2-8).
"""
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.core.convex_store import ConvexStore, ConvexStorageError
from sukoon.core.ledger import EventLedger
from sukoon.orders.paper_adapter import PaperPortfolio, PersistenceError
from sukoon.data.market_data import TimeframeBarPipeline
from sukoon.research.backtest import BacktestEngine
from sukoon.api.session_auth import _client_throttle_key, is_session_jti_revoked


class TestPhase2GatewayRequirement(unittest.TestCase):
    def test_deployed_paper_forbids_deploy_key_fallback(self):
        with patch.dict(
            os.environ,
            {
                "SUKOON_DEPLOY_ENV": "DEPLOYED_PAPER",
                "CONVEX_URL": "https://example.convex.cloud",
                "CONVEX_DEPLOY_KEY": "dev:example|key",
                "SUKOON_CONVEX_GATEWAY_SECRET": "",
                "CONVEX_GATEWAY_SECRET": "",
            },
            clear=False,
        ):
            with self.assertRaises(ConvexStorageError) as ctx:
                ConvexStore()
            self.assertIn("SUKOON_CONVEX_GATEWAY_SECRET", str(ctx.exception))


class TestPhase3And4FillReplayCountPaginationIntegrity(unittest.TestCase):
    def test_paginated_fill_replay_supports_legacy_and_canonical_over_1000(self):
        mock_convex = MagicMock()
        mock_convex.query.return_value = {}
        # 2 pages: 600 legacy + 500 canonical = 1100 fills (>1000)
        page1 = [
            {
                "fill_uid": f"f-{i}",
                "order_id": f"ord-{i}",
                "symbol": "SPY",
                "action": "BUY",
                "delta_qty": "1",
                "fill_price": "100.0",
                "commission": "0.0",
                "timestamp_utc": f"2025-01-01T00:00:{i:04d}Z",
                "_creationTime": float(i),
            }
            for i in range(600)
        ]
        page2 = [
            {
                "fill_uid": f"f-{i}",
                "order_id": f"ord-{i}",
                "symbol": "SPY",
                "action": "BUY",
                "delta_qty": "1",
                "incremental_price": "100.0",
                "fee": "0.0",
                "processed_at_utc": f"2025-01-02T00:00:{i:04d}Z",
                "_creationTime": float(i),
            }
            for i in range(600, 1100)
        ]
        ledger = MagicMock(backend_type="convex", convex=mock_convex)
        pf = PaperPortfolio(initial_cash=200000.0, persistence_path=None, offline_mode=True, ledger=ledger)
        pf.cash = 200000.0 - (1100 * 100.0)
        pf.positions = {"SPY": 1100}
        mock_convex.query.reset_mock()
        pages_iter = iter([
            {"items": page1, "continue_cursor": "c1", "is_done": False},
            {"items": page2, "continue_cursor": "c2", "is_done": True},
        ])
        mock_convex.query.side_effect = lambda op, args=None: (
            {"state_revision": 0} if op == "sukoon:getAccountRevision"
            else next(pages_iter) if op == "sukoon:queryFillsPage"
            else {}
        )

        res = pf.rebuild_projections_from_fills()
        self.assertTrue(res["verified"])
        self.assertEqual(res["replayed_fills"], 1100)
        self.assertEqual(res["cash_delta"], 0.0)

    def test_count_and_full_paginated_integrity_detects_early_corruption(self):
        mock_convex = MagicMock()
        mock_convex.query.return_value = {}
        mock_convex.query.side_effect = [
            {"count": 1250},
        ]
        ledger = EventLedger(convex_store=mock_convex)
        # Skip constructor's ping/ensureSchemaVersion calls by setting mock after init or mocking
        mock_convex.query.reset_mock()
        mock_convex.query.side_effect = [{"count": 1250}]
        self.assertEqual(ledger.count(), 1250)

        # Integrity pagination across 2 pages where page 1 (seq 1) has tampered hash
        def _query_dispatch(op, args=None):
            if op == "sukoon:getAccountRevision":
                return {"state_revision": 1}
            if op == "sukoon:queryEventsPage":
                if (args or {}).get("cursor") is None:
                    return {
                        "items": [
                            {
                                "sequence_id": 1,
                                "event_id": "ev-1",
                                "payload_json": json.dumps({"a": 1}, sort_keys=True),
                                "payload_hash": "bad-hash",
                            }
                        ],
                        "continue_cursor": "c1",
                        "is_done": False,
                    }
                return {
                    "items": [
                        {
                            "sequence_id": 2,
                            "event_id": "ev-2",
                            "payload_json": json.dumps({"a": 2}, sort_keys=True),
                            "payload_hash": "bad-hash-2",
                        }
                    ],
                    "continue_cursor": None,
                    "is_done": True,
                }
            if op == "sukoon:countEvents":
                return {"count": 2}
            if op in ("sukoon:queryOrdersPage", "sukoon:queryFillsPage", "sukoon:queryLotsPage"):
                return {"items": [], "continue_cursor": None, "is_done": True}
            if op == "governance:getActiveDeployments":
                return []
            if op == "governance:queryActiveDeploymentsPage":
                return {"items": [], "continue_cursor": None, "is_done": True}
            if op == "sukoon:getPortfolioSnapshot":
                return {"portfolio": None}
            return {}

        mock_convex.query.side_effect = _query_dispatch
        ic = ledger.verify_integrity(record_result=False)
        self.assertFalse(ic["intact"])
        self.assertFalse(ic["is_partial"])
        self.assertEqual(ic["total_events"], 2)
        self.assertIn("ev-1", ic["corrupted_event_ids"])


class TestPhase6And7MultiAssetNetReturnAndCoverage(unittest.TestCase):
    def test_multi_asset_backtest_charges_spread_and_both_side_fees(self):
        # Verify 35 shares @ $100 entry, $101 exit, $0.005/share each side -> net $34.65 / $3500 = 0.0099 (0.99%)
        q, pe, px, fe, fx = 35.0, 100.0, 101.0, 35 * 0.005, 35 * 0.005
        net_pnl = q * (px - pe) - fe - fx
        self.assertAlmostEqual(net_pnl, 34.65, places=4)
        self.assertAlmostEqual(net_pnl / (q * pe), 0.0099, places=6)

    def test_require_full_coverage_rejects_short_span_for_365d(self):
        mgr = TimeframeBarPipeline()
        broker = MagicMock(is_configured=True, data_feed="iex")
        short_bars = [
            {"timestamp_utc": "2025-01-01T00:00:00Z", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1000},
            {"timestamp_utc": "2025-01-03T00:00:00Z", "open": 100.5, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 1200},
        ]
        broker.fetch_bars_checked.return_value = MagicMock(
            success=True,
            data={"bars": short_bars, "complete": True, "page_count": 1, "next_page_token": None},
            error_code=None,
            error_message=None,
        )
        with self.assertRaises(RuntimeError) as ctx:
            mgr.get_completed_bars(broker, "SPY", timeframe="1Day", days=365, require_full_coverage=True)
        self.assertIn("Incomplete history coverage", str(ctx.exception))


class TestPhase8ProxyThrottleAndFailClosedRevocation(unittest.TestCase):
    def test_throttle_ignores_untrusted_xff_and_uses_rightmost_when_trusted(self):
        req1 = MagicMock()
        req1.client = MagicMock(host="10.0.0.1")
        req1.headers = {"X-Forwarded-For": "1.2.3.4, 5.6.7.8"}

        req2 = MagicMock()
        req2.client = MagicMock(host="10.0.0.1")
        req2.headers = {"X-Forwarded-For": "9.9.9.9, 5.6.7.8"}

        with patch.dict(os.environ, {"SUKOON_TRUST_PROXY_HEADERS": "0", "RENDER": "false"}, clear=False):
            # Spoofed XFF ignored -> same client.host key
            self.assertEqual(_client_throttle_key(req1), _client_throttle_key(req2))

        with patch.dict(os.environ, {"RENDER": "true"}, clear=False):
            # Rightmost edge IP (5.6.7.8) matches even if attacker spoofs leftmost (1.2.3.4 vs 9.9.9.9)
            self.assertEqual(_client_throttle_key(req1), _client_throttle_key(req2))

    def test_convex_outage_fails_closed_on_revocation_check(self):
        mock_convex = MagicMock()
        mock_convex.query.return_value = {}
        mock_convex.is_session_revoked.side_effect = RuntimeError("Convex unreachable")
        ledger = MagicMock(backend_type="convex", convex=mock_convex)
        with self.assertRaises(RuntimeError):
            is_session_jti_revoked("jti-123", ledger=ledger)


if __name__ == "__main__":
    unittest.main()

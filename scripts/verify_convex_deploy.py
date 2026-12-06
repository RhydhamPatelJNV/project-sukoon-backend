"""
Safe post-deploy Convex compatibility check for Project Sukoon.
Verifies that the target Convex deployment configured via CONVEX_SITE_URL/CONVEX_URL
and SUKOON_CONVEX_GATEWAY_SECRET exposes every query required by startup recovery.
Never prints secrets, deploy keys, or full private URLs.
"""
from __future__ import annotations

import os
import sys
from urllib.parse import urlparse

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.core.convex_store import ConvexStore  # noqa: E402


REQUIRED_READ_OPS = [
    ("sukoon:ping", {}),
    ("sukoon:getAccountRevision", {}),
    ("sukoon:countEvents", {}),
    ("sukoon:queryEventsPage", {"limit": 1, "cursor": None}),
    ("sukoon:queryOrdersPage", {"limit": 1, "cursor": None}),
    ("sukoon:queryLotsPage", {"limit": 1, "cursor": None}),
    ("sukoon:queryFillsPage", {"limit": 1, "cursor": None}),
    ("sukoon:queryProcessedFillsPage", {"limit": 1, "cursor": None}),
    ("sukoon:queryIdempotencyPage", {"limit": 1, "cursor": None}),
    ("sukoon:getPortfolioSnapshot", {}),
    ("sukoon:getSystemControlState", {}),
    ("governance:queryActiveDeploymentsPage", {"limit": 1, "cursor": None}),
    ("governance:listStrategyLifecycles", {}),
    ("governance:countExperimentTrials", {"evaluation_status": "TESTED", "limit": 1, "cursor": None}),
    ("governance:queryExperimentCandidatesPage", {"strategy_id": "AUTO_EMA_TREND_MOMENTUM", "evaluation_status": "TESTED", "limit": 1, "cursor": None}),
]


def main() -> int:
    store = ConvexStore()
    host = urlparse(store.site_url or store.convex_url).netloc or "<unknown-host>"
    print(f"[verify_convex_deploy] Checking target host={host} gateway={store.use_gateway}")
    failures = []
    for op, args in REQUIRED_READ_OPS:
        try:
            store.query(op, args)
            print(f"  OK   {op}")
        except Exception as exc:
            print(f"  FAIL {op}: {type(exc).__name__}")
            failures.append(op)
    store.close()
    if failures:
        print(f"[verify_convex_deploy] FAILED ({len(failures)} operations): {failures}")
        return 1
    print(f"[verify_convex_deploy] ALL {len(REQUIRED_READ_OPS)} REQUIRED OPERATIONS VERIFIED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

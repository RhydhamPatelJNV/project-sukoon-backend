"""
Project Sukoon — Sukoon Guardian Models & Decision Envelopes
Complying with SUK-RISK-0001, SUK-RISK-0005, and ADR-002.
Authoritative versioned risk policy preserving the stricter effective restrictions (Section 8.1)
and order-fingerprint-bound HMAC-SHA256 authorization tokens (Section 8.4).
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class GuardianPolicy:
    """User-approved authoritative risk thresholds. Cortex CANNOT modify this."""
    policy_id: str = "SUK-RISK-POLICY-V1"
    policy_version: str = "1.1.0"
    effective_timestamp_utc: str = "2026-11-29T00:00:00+00:00"
    authorization_source: str = "STRICTER_LIMIT_RECONCILIATION_V1"
    max_position_pct: float = 0.10          # Max 10% notional in single stock
    max_drawdown_pct: float = 0.05          # 5% Max trailing drawdown (stricter than 6% env)
    daily_loss_limit_pct: float = 0.02      # 2% Daily loss halts trading
    cash_only_enforced: bool = True         # LRS mandate: Zero margin/shorting
    max_order_notional: float = 10000.0     # $10,000 cap (stricter than legacy $25,000)
    quote_freshness_seconds: float = 5.0    # 5.0s max quote age (stricter than legacy 15.0s)
    iex_limit_orders_only: bool = True      # Alpaca Basic: No market orders on IEX
    live_risk_budget: float = 0.0           # Default live risk is ZERO
    conflict_flags: Tuple[str, ...] = (
        "max_drawdown_pct: 0.05 enforced (stricter than render.yaml 0.06)",
        "max_order_notional: 10000.0 enforced (stricter than legacy 25000.0)",
        "quote_freshness_seconds: 5.0 enforced (stricter than legacy 15.0)",
    )


def compute_order_fingerprint(
    symbol: str,
    action: str,
    quantity: int,
    order_type: str,
    limit_price: Optional[float],
    time_in_force: str,
    environment: str,
    strategy_id: str,
    policy_hash: str,
    extended_hours: bool = False,
) -> str:
    """Computes an immutable SHA-256 fingerprint binding all critical order & policy parameters."""
    canonical = (
        f"{symbol.upper()}|{action}|{quantity}|{order_type}|"
        f"{f'{limit_price:.4f}' if limit_price is not None else 'NONE'}|"
        f"{time_in_force}|{environment.upper()}|{strategy_id}|{policy_hash}|{extended_hours}"
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class GuardianDecision:
    decision_id: str
    order_id: str
    approved: bool
    mode: str
    reasons: List[str]
    evaluated_at_utc: str
    policy_hash: str
    pass_token: Optional[str] = None
    order_fingerprint: str = ""
    policy_version: str = "1.1.0"
    expires_at_utc: str = ""
    check_results: Dict[str, bool] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        order_id: str,
        approved: bool,
        mode: str,
        reasons: List[str],
        policy: GuardianPolicy,
        secret_signing_key: str,
        order_fingerprint: str = "",
        check_results: Optional[Dict[str, bool]] = None,
        ttl_seconds: int = 30,
    ) -> GuardianDecision:
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.isoformat()
        expires_str = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()
        policy_bytes = json.dumps(asdict(policy), sort_keys=True).encode("utf-8")
        pol_hash = hashlib.sha256(policy_bytes).hexdigest()

        token = None
        if approved:
            msg = f"{order_id}|{order_fingerprint}|{mode}|{pol_hash}|{now_str}|{expires_str}".encode("utf-8")
            token = hmac.new(secret_signing_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()

        dec_id = f"gdec-{hashlib.sha256(f'{order_id}-{now_str}'.encode()).hexdigest()[:16]}"
        return cls(
            decision_id=dec_id,
            order_id=order_id,
            approved=approved,
            mode=mode,
            reasons=reasons,
            evaluated_at_utc=now_str,
            policy_hash=pol_hash,
            pass_token=token,
            order_fingerprint=order_fingerprint,
            policy_version=policy.policy_version,
            expires_at_utc=expires_str,
            check_results=check_results or {},
        )

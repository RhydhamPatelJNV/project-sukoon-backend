"""
Project Sukoon — Sukoon Guardian Pre-Trade Risk Engine
Deterministic, isolated, and non-overridable by Cortex or LLMs.
Enforces 10+ deterministic interlocks, fail-closed input validation,
and replay-protected order-fingerprint HMAC verification (Section 8).
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Deque, Dict, List, Optional, Tuple

from sukoon.data.symbols import SymbolMaster
from sukoon.guardian.kill_switch import KillSwitchController
from sukoon.guardian.lrs_check import LRSComplianceChecker
from sukoon.guardian.models import (
    GuardianDecision,
    GuardianPolicy,
    compute_order_fingerprint,
)
from sukoon.orders.models import Order, OrderAction, OrderType


class SukoonGuardianEngine:
    """The central deterministic risk authority for Project Sukoon."""

    def __init__(
        self,
        policy: Optional[GuardianPolicy] = None,
        signing_key: Optional[str] = None,
        symbol_master: Optional[SymbolMaster] = None,
    ) -> None:
        self.policy = policy or GuardianPolicy()
        env_key = os.getenv("SUKOON_GUARDIAN_SECRET_KEY")
        op_key = os.getenv("SUKOON_OPERATOR_API_KEY")
        key = signing_key or env_key or "DEV_TEST_GUARDIAN_SECRET_KEY_MIN_32_BYTES"

        # Enforce Section 7.2-7.4: Independent Guardian signing key in DEPLOYED_PAPER / LIVE / PRODUCTION
        is_deployed = (
            os.getenv("SUKOON_ENV", "").upper() in ("LIVE", "PRODUCTION")
            or os.getenv("SUKOON_DEPLOY_ENV", "").upper() in ("DEPLOYED_PAPER", "LIVE")
            or os.getenv("RENDER", "").lower() == "true"
        )
        if is_deployed and (
            not env_key
            or env_key.startswith("change-me")
            or env_key.startswith("DEV_TEST_")
            or len(env_key.strip()) < 32
        ):
            raise RuntimeError(
                "CRITICAL SECURITY VETO: Insecure or missing SUKOON_GUARDIAN_SECRET_KEY in deployed environment."
            )
        if env_key and op_key and hmac.compare_digest(env_key.strip(), op_key.strip()):
            raise RuntimeError(
                "CRITICAL SECURITY VETO: SUKOON_GUARDIAN_SECRET_KEY must be independent from SUKOON_OPERATOR_API_KEY."
            )

        self.signing_key = key
        self.symbol_master = symbol_master or SymbolMaster()
        self.kill_switch = KillSwitchController()
        self.lrs_checker = LRSComplianceChecker()
        self.veto_count_today: int = 0
        self._consumed_decisions: Deque[str] = collections.deque(maxlen=2000)

    def _policy_hash(self) -> str:
        policy_bytes = json.dumps(asdict(self.policy), sort_keys=True).encode("utf-8")
        return hashlib.sha256(policy_bytes).hexdigest()

    def _order_fingerprint(self, order: Order, pol_hash: str) -> str:
        action_val = order.action.value if hasattr(order.action, "value") else str(order.action)
        type_val = order.order_type.value if hasattr(order.order_type, "value") else str(order.order_type)
        tif_val = order.time_in_force.value if hasattr(order.time_in_force, "value") else str(order.time_in_force)
        return compute_order_fingerprint(
            symbol=order.symbol,
            action=action_val,
            quantity=order.quantity,
            order_type=type_val,
            limit_price=order.limit_price,
            time_in_force=tif_val,
            environment=order.environment,
            strategy_id=order.strategy_id,
            policy_hash=pol_hash,
            extended_hours=getattr(order, "extended_hours", False),
        )

    def evaluate_order(
        self,
        order: Order,
        current_cash: float,
        portfolio_equity: float,
        current_position_qty: int,
        latest_quote_age_seconds: float,
        is_reconciled: bool,
        intraday_loss_pct: float,
        trailing_drawdown_pct: float,
        active_feed: str = "iex",
        quote_spread_pct: Optional[float] = None,
        is_paused: bool = False,
        safe_mode: bool = False,
        pending_buy_qty: int = 0,
        pending_buy_notional: float = 0.0,
    ) -> GuardianDecision:
        veto_reasons: List[str] = []
        checks: Dict[str, bool] = {}

        # Interlock 0: Operational state & fail-closed input validation
        checks["operational_not_paused"] = not is_paused and not safe_mode
        if is_paused or safe_mode:
            veto_reasons.append("VETO: System is PAUSED or in SAFE_MODE. New entries prohibited.")

        checks["valid_order_params"] = (
            order.quantity > 0
            and (order.order_type != OrderType.LIMIT or (order.limit_price is not None and order.limit_price > 0))
        )
        if not checks["valid_order_params"]:
            veto_reasons.append("VETO: Invalid order quantity or non-positive limit price.")

        checks["valid_account_inputs"] = (
            current_cash >= 0.0
            and portfolio_equity > 0.0
            and latest_quote_age_seconds >= 0.0
        )
        if not checks["valid_account_inputs"]:
            veto_reasons.append("VETO: Missing or invalid account/quote risk inputs (fail-closed).")

        # Interlock 1: Kill-Switch Check
        checks["kill_switch_clear"] = not self.kill_switch.is_active
        if not checks["kill_switch_clear"]:
            veto_reasons.append(f"VETO: Kill-switch engaged ({self.kill_switch.trigger_reason}).")

        # Interlock 2: Reconciliation State
        checks["broker_reconciled"] = bool(is_reconciled)
        if not checks["broker_reconciled"]:
            veto_reasons.append("VETO: Unreconciled broker state detected. Safe mode active.")

        # Interlock 3: Drawdown Floor & Daily Loss Limit
        checks["trailing_drawdown_ok"] = trailing_drawdown_pct < self.policy.max_drawdown_pct
        if not checks["trailing_drawdown_ok"]:
            self.kill_switch.engage(
                f"Trailing drawdown {trailing_drawdown_pct:.2%} breached {self.policy.max_drawdown_pct:.2%}"
            )
            veto_reasons.append(f"VETO: Max drawdown limit breached ({trailing_drawdown_pct:.2%}).")

        checks["daily_loss_ok"] = intraday_loss_pct < self.policy.daily_loss_limit_pct
        if not checks["daily_loss_ok"]:
            veto_reasons.append(f"VETO: Daily loss limit breached ({intraday_loss_pct:.2%}). Trading halted for day.")

        # Interlock 4: India LRS Compliance (Cash-only, no shorting, no leverage; deduct pending buys)
        lrs_ok = True
        if self.policy.cash_only_enforced:
            available_cash = max(0.0, current_cash - pending_buy_notional)
            lrs_ok, lrs_msg = self.lrs_checker.verify_order_compliance(order, available_cash, current_position_qty)
            if not lrs_ok:
                veto_reasons.append(lrs_msg)
        checks["lrs_cash_only_ok"] = lrs_ok

        # Interlock 5: Symbol Tradability & Universe Check
        tradable, sym_msg = self.symbol_master.is_tradable(order.symbol)
        checks["symbol_tradable"] = tradable
        if not tradable:
            veto_reasons.append(f"VETO: {sym_msg}")

        # Interlock 6: Quote Freshness & Spread
        checks["quote_fresh"] = latest_quote_age_seconds <= self.policy.quote_freshness_seconds
        if not checks["quote_fresh"]:
            veto_reasons.append(
                f"VETO: Stale quote ({latest_quote_age_seconds:.1f}s > {self.policy.quote_freshness_seconds:.1f}s limit)."
            )

        if quote_spread_pct is not None:
            checks["spread_ok"] = quote_spread_pct <= 0.02
            if not checks["spread_ok"]:
                veto_reasons.append(f"VETO: Excessive quote spread ({quote_spread_pct:.2%} > 2.00%).")

        # Interlock 7: IEX Feed Limit-Order Requirement
        iex_ok = True
        if active_feed == "iex" and self.policy.iex_limit_orders_only and order.order_type == OrderType.MARKET:
            iex_ok = False
            veto_reasons.append("VETO: MARKET orders prohibited on Alpaca Basic IEX feed. Must use LIMIT order.")
        checks["iex_limit_only_ok"] = iex_ok

        # Interlock 8: Single Order Size / Notional Cap
        est_notional = order.quantity * (order.limit_price or 0.0)
        checks["order_notional_ok"] = est_notional <= self.policy.max_order_notional
        if not checks["order_notional_ok"]:
            veto_reasons.append(
                f"VETO: Order notional ${est_notional:,.2f} exceeds cap of ${self.policy.max_order_notional:,.2f}."
            )

        # Interlock 9: Single Stock Projected Portfolio Concentration (includes pending buys)
        conc_ok = True
        if portfolio_equity > 0:
            target_pos_val = (current_position_qty + pending_buy_qty + order.quantity) * (order.limit_price or 0.0)
            concentration_pct = target_pos_val / portfolio_equity
            if order.action == OrderAction.BUY and concentration_pct > self.policy.max_position_pct:
                conc_ok = False
                veto_reasons.append(
                    f"VETO: Projected position concentration {concentration_pct:.2%} (incl. {pending_buy_qty} pending) exceeds max limit of {self.policy.max_position_pct:.2%}."
                )
        checks["position_concentration_ok"] = conc_ok

        # Interlock 10: Live Risk Allocation (Strict zero default)
        live_ok = not (order.environment == "LIVE" and self.policy.live_risk_budget <= 0.0)
        checks["live_budget_ok"] = live_ok
        if not live_ok:
            veto_reasons.append("VETO: Live risk budget is $0.00. Explicit user activation required.")

        approved = len(veto_reasons) == 0
        if not approved:
            self.veto_count_today += 1

        pol_hash = self._policy_hash()
        fingerprint = self._order_fingerprint(order, pol_hash)

        return GuardianDecision.create(
            order_id=order.order_id,
            approved=approved,
            mode=order.environment,
            reasons=veto_reasons if not approved else ["PASSED_ALL_DETERMINISTIC_INTERLOCKS"],
            policy=self.policy,
            secret_signing_key=self.signing_key,
            order_fingerprint=fingerprint,
            check_results=checks,
        )

    def verify_decision_token(self, order: Order, decision: GuardianDecision) -> Tuple[bool, str]:
        """Verifies HMAC authorization, order fingerprint binding, expiry, policy hash, and replay."""
        if not decision.approved or not decision.pass_token:
            return False, "Decision was not approved or missing pass_token"
        if decision.decision_id in self._consumed_decisions:
            return False, f"Replay detected: decision {decision.decision_id} already consumed"
        if decision.order_id != order.order_id:
            return False, "Order ID mismatch"
        if decision.mode != order.environment:
            return False, "Cross-environment authorization reuse blocked"

        pol_hash = self._policy_hash()
        if decision.policy_hash != pol_hash:
            return False, "Risk policy changed since authorization"

        expected_fp = self._order_fingerprint(order, pol_hash)
        if decision.order_fingerprint != expected_fp:
            return False, "Order fingerprint mismatch (order modified after Guardian approval)"

        if decision.expires_at_utc:
            exp_dt = datetime.fromisoformat(decision.expires_at_utc)
            if datetime.now(timezone.utc) > exp_dt:
                return False, "Guardian authorization token expired"

        msg = (
            f"{decision.order_id}|{decision.order_fingerprint}|{decision.mode}|"
            f"{decision.policy_hash}|{decision.evaluated_at_utc}|{decision.expires_at_utc}"
        ).encode("utf-8")
        expected_sig = hmac.new(self.signing_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, decision.pass_token):
            return False, "Invalid Guardian HMAC signature"

        self._consumed_decisions.append(decision.decision_id)
        return True, "VERIFIED"

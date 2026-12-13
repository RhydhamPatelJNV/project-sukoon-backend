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
import math
import os
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Deque, Dict, List, Optional, Tuple, Union

from sukoon.data.symbols import SymbolMaster
from sukoon.guardian.kill_switch import KillSwitchController
from sukoon.guardian.lrs_check import CashOnlyShortSaleGuard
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
        self.cash_guard = CashOnlyShortSaleGuard()
        self.lrs_checker = self.cash_guard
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
        current_cash: Union[float, int, Decimal, str],
        portfolio_equity: Union[float, int, Decimal, str],
        current_position_qty: Union[float, int, Decimal, str],
        latest_quote_age_seconds: Union[float, int, Decimal, str],
        is_reconciled: bool,
        intraday_loss_pct: Union[float, int, Decimal, str],
        trailing_drawdown_pct: Union[float, int, Decimal, str],
        active_feed: str = "unknown",
        quote_spread_pct: Optional[Union[float, int, Decimal, str]] = None,
        is_paused: bool = False,
        safe_mode: bool = False,
        pending_buy_qty: Union[float, int, Decimal, str] = 0.0,
        pending_buy_notional: Union[float, int, Decimal, str] = 0.0,
        current_mark_price: Optional[Union[float, int, Decimal, str]] = None,
        slippage_buffer_pct: Union[float, int, Decimal, str] = 0.01,
    ) -> GuardianDecision:
        veto_reasons: List[str] = []
        checks: Dict[str, bool] = {}

        def _to_exact_decimal(val: Any) -> Optional[Decimal]:
            if val is None or isinstance(val, bool):
                return None
            try:
                d = val if isinstance(val, Decimal) else Decimal(str(val))
            except (InvalidOperation, ValueError, TypeError):
                return None
            return d if d.is_finite() else None

        # Interlock 0: Operational state & fail-closed finite Decimal input validation
        checks["operational_not_paused"] = not is_paused and not safe_mode
        if is_paused or safe_mode:
            veto_reasons.append("VETO: System is PAUSED or in SAFE_MODE. New entries prohibited.")

        qty_dec = _to_exact_decimal(order.quantity)
        limit_price_dec = _to_exact_decimal(order.limit_price) if order.limit_price is not None else None
        qty_valid = qty_dec is not None and qty_dec > Decimal("0")
        limit_valid = (
            order.order_type != OrderType.LIMIT
            or (limit_price_dec is not None and limit_price_dec > Decimal("0"))
        )
        checks["valid_order_params"] = qty_valid and limit_valid
        if not checks["valid_order_params"]:
            veto_reasons.append("VETO: Invalid order quantity or non-positive/non-finite limit price.")

        cash_dec = _to_exact_decimal(current_cash)
        equity_dec = _to_exact_decimal(portfolio_equity)
        pos_dec = _to_exact_decimal(current_position_qty)
        quote_age_dec = _to_exact_decimal(latest_quote_age_seconds)
        intraday_loss_dec = _to_exact_decimal(intraday_loss_pct)
        trailing_dd_dec = _to_exact_decimal(trailing_drawdown_pct)
        pending_qty_dec = _to_exact_decimal(pending_buy_qty)
        pending_notional_dec = _to_exact_decimal(pending_buy_notional)
        slippage_dec = _to_exact_decimal(slippage_buffer_pct)
        mark_dec = _to_exact_decimal(current_mark_price) if current_mark_price is not None else None
        spread_dec = _to_exact_decimal(quote_spread_pct) if quote_spread_pct is not None else None

        mark_valid = current_mark_price is None or (mark_dec is not None and mark_dec > Decimal("0"))
        spread_valid = quote_spread_pct is None or (spread_dec is not None and spread_dec >= Decimal("0"))
        risk_inputs_finite = (
            cash_dec is not None
            and equity_dec is not None
            and pos_dec is not None
            and quote_age_dec is not None
            and intraday_loss_dec is not None
            and trailing_dd_dec is not None
            and pending_qty_dec is not None
            and pending_notional_dec is not None
            and slippage_dec is not None
            and mark_valid
            and spread_valid
        )
        checks["valid_account_inputs"] = (
            risk_inputs_finite
            and cash_dec >= Decimal("0")  # type: ignore[operator]
            and equity_dec > Decimal("0")  # type: ignore[operator]
            and pos_dec >= Decimal("0")  # type: ignore[operator]
            and quote_age_dec >= Decimal("0")  # type: ignore[operator]
            and pending_qty_dec >= Decimal("0")  # type: ignore[operator]
            and pending_notional_dec >= Decimal("0")  # type: ignore[operator]
            and intraday_loss_dec >= Decimal("0")  # type: ignore[operator]
            and trailing_dd_dec >= Decimal("0")  # type: ignore[operator]
            and slippage_dec >= Decimal("0")  # type: ignore[operator]
        )
        if not checks["valid_account_inputs"]:
            veto_reasons.append("VETO: Missing, non-finite, or invalid account/quote risk inputs (fail-closed).")

        # Interlock 1: Kill-Switch Check
        checks["kill_switch_clear"] = not self.kill_switch.is_active
        if not checks["kill_switch_clear"]:
            veto_reasons.append(f"VETO: Kill-switch engaged ({self.kill_switch.trigger_reason}).")

        # Interlock 2: Reconciliation State
        checks["broker_reconciled"] = bool(is_reconciled)
        if not checks["broker_reconciled"]:
            veto_reasons.append("VETO: Unreconciled broker state detected. Safe mode active.")

        # Interlock 3: Drawdown Floor & Daily Loss Limit (exact unrounded Decimal comparison)
        trailing_ok = trailing_dd_dec is not None and (
            trailing_dd_dec < Decimal(str(self.policy.max_drawdown_pct))
        )
        checks["trailing_drawdown_ok"] = trailing_ok
        if not checks["trailing_drawdown_ok"]:
            dd_disp = f"{float(trailing_dd_dec):.2%}" if trailing_dd_dec is not None else "INVALID"
            self.kill_switch.engage(
                f"Trailing drawdown {dd_disp} breached {self.policy.max_drawdown_pct:.2%}"
            )
            veto_reasons.append(f"VETO: Max drawdown limit breached ({dd_disp}).")

        daily_ok = intraday_loss_dec is not None and (
            intraday_loss_dec < Decimal(str(self.policy.daily_loss_limit_pct))
        )
        checks["daily_loss_ok"] = daily_ok
        if not checks["daily_loss_ok"]:
            loss_disp = f"{float(intraday_loss_dec):.2%}" if intraday_loss_dec is not None else "INVALID"
            veto_reasons.append(f"VETO: Daily loss limit breached ({loss_disp}). Trading halted for day.")

        # Compute conservative worst-case notional using exact Decimal arithmetic
        new_notional_dec: Optional[Decimal] = None
        if qty_valid:
            if order.order_type == OrderType.LIMIT and limit_price_dec is not None and limit_price_dec > Decimal("0"):
                new_notional_dec = qty_dec * limit_price_dec  # type: ignore[operator]
            elif mark_dec is not None and mark_dec > Decimal("0") and slippage_dec is not None:
                new_notional_dec = qty_dec * mark_dec * (Decimal("1") + max(Decimal("0"), slippage_dec))  # type: ignore[operator]

        # Interlock 4: Cash-Only & No-Short-Sale Guard (deduct pending buy reserves in Decimal)
        cash_only_ok = True
        if self.policy.cash_only_enforced:
            if risk_inputs_finite and cash_dec is not None and pending_notional_dec is not None and pos_dec is not None:
                available_cash_dec = max(Decimal("0"), cash_dec - pending_notional_dec)
                cash_only_ok, cash_msg = self.cash_guard.verify_order_compliance(
                    order,
                    available_cash_dec,
                    pos_dec,
                    estimated_cost=new_notional_dec if order.action == OrderAction.BUY else None,
                )
            else:
                cash_only_ok, cash_msg = False, "CASH-ONLY VETO: Invalid or non-finite cash/position inputs."
            if not cash_only_ok:
                veto_reasons.append(cash_msg)
        checks["lrs_cash_only_ok"] = cash_only_ok
        checks["cash_only_ok"] = cash_only_ok

        # Interlock 5: Symbol Tradability & Universe Check
        tradable, sym_msg = self.symbol_master.is_tradable(order.symbol)
        checks["symbol_tradable"] = tradable
        if not tradable:
            veto_reasons.append(f"VETO: {sym_msg}")

        # Interlock 6: Quote Freshness & Spread
        checks["quote_fresh"] = (
            quote_age_dec is not None
            and Decimal("0") <= quote_age_dec <= Decimal(str(self.policy.quote_freshness_seconds))
        )
        if not checks["quote_fresh"]:
            age_disp = float(quote_age_dec) if quote_age_dec is not None else float("nan")
            veto_reasons.append(
                f"VETO: Stale quote ({age_disp:.1f}s > {self.policy.quote_freshness_seconds:.1f}s limit)."
            )

        if quote_spread_pct is not None:
            checks["spread_ok"] = spread_dec is not None and Decimal("0") <= spread_dec <= Decimal("0.02")
            if not checks["spread_ok"]:
                sp_disp = f"{float(spread_dec):.2%}" if spread_dec is not None else "INVALID"
                veto_reasons.append(f"VETO: Excessive quote spread ({sp_disp} > 2.00%).")

        # Interlock 7: Restrictive Feed Limit-Order Requirement (IEX or unknown feed forbids MARKET orders)
        feed_norm = str(active_feed or "unknown").strip().lower()
        iex_ok = True
        if feed_norm in ("iex", "unknown", "") and self.policy.iex_limit_orders_only and order.order_type == OrderType.MARKET:
            iex_ok = False
            veto_reasons.append(f"VETO: MARKET orders prohibited on feed '{feed_norm}'. Must use LIMIT order.")
        checks["iex_limit_only_ok"] = iex_ok

        # Interlock 8: Single Order Size / Notional Cap (exact Decimal comparison)
        max_order_notional_dec = Decimal(str(self.policy.max_order_notional))
        notional_ok = new_notional_dec is not None and new_notional_dec <= max_order_notional_dec
        checks["order_notional_ok"] = notional_ok
        if not notional_ok:
            notional_disp = float(new_notional_dec) if new_notional_dec is not None else float("nan")
            veto_reasons.append(
                f"VETO: Order notional ${notional_disp:,.2f} exceeds cap of ${self.policy.max_order_notional:,.2f}."
            )

        # Interlock 9: Single Stock Projected Portfolio Concentration (exact Decimal comparison)
        # V_current = q_current * P_mark; V_projected = V_current + V_pending_buys + V_new_order_worst
        conc_ok = True
        if order.action == OrderAction.BUY and equity_dec is not None and equity_dec > Decimal("0") and risk_inputs_finite:
            v_current_dec = Decimal("0")
            if pos_dec is not None and pos_dec > Decimal("0"):
                if mark_dec is None or mark_dec <= Decimal("0"):
                    conc_ok = False
                    veto_reasons.append("VETO: Missing or invalid current mark price for existing holding concentration check.")
                else:
                    v_current_dec = pos_dec * mark_dec

            if new_notional_dec is None:
                conc_ok = False
                veto_reasons.append("VETO: Cannot compute worst-case order notional for concentration check.")
            elif conc_ok and pending_notional_dec is not None:
                v_projected_dec = v_current_dec + pending_notional_dec + new_notional_dec
                concentration_dec = v_projected_dec / equity_dec
                max_pos_pct_dec = Decimal(str(self.policy.max_position_pct))
                if concentration_dec > max_pos_pct_dec:
                    conc_ok = False
                    veto_reasons.append(
                        f"VETO: Projected position concentration {float(concentration_dec):.2%} "
                        f"(existing=${float(v_current_dec):,.2f}, pending=${float(pending_notional_dec):,.2f}, new=${float(new_notional_dec):,.2f}) "
                        f"exceeds max limit of {self.policy.max_position_pct:.2%}."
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

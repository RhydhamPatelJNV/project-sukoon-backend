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
        current_cash: float,
        portfolio_equity: float,
        current_position_qty: float,
        latest_quote_age_seconds: float,
        is_reconciled: bool,
        intraday_loss_pct: Union[float, int, Decimal, str],
        trailing_drawdown_pct: Union[float, int, Decimal, str],
        active_feed: str = "unknown",
        quote_spread_pct: Optional[float] = None,
        is_paused: bool = False,
        safe_mode: bool = False,
        pending_buy_qty: float = 0.0,
        pending_buy_notional: float = 0.0,
        current_mark_price: Optional[float] = None,
        slippage_buffer_pct: float = 0.01,
    ) -> GuardianDecision:
        veto_reasons: List[str] = []
        checks: Dict[str, bool] = {}

        # Interlock 0: Operational state & fail-closed finite input validation
        checks["operational_not_paused"] = not is_paused and not safe_mode
        if is_paused or safe_mode:
            veto_reasons.append("VETO: System is PAUSED or in SAFE_MODE. New entries prohibited.")

        qty_valid = math.isfinite(float(order.quantity)) and float(order.quantity) > 0.0
        limit_valid = (
            order.order_type != OrderType.LIMIT
            or (order.limit_price is not None and math.isfinite(float(order.limit_price)) and float(order.limit_price) > 0.0)
        )
        checks["valid_order_params"] = qty_valid and limit_valid
        if not checks["valid_order_params"]:
            veto_reasons.append("VETO: Invalid order quantity or non-positive/non-finite limit price.")

        def _to_exact_decimal(val: Union[float, int, Decimal, str]) -> Optional[Decimal]:
            if isinstance(val, bool):
                return None
            try:
                d = val if isinstance(val, Decimal) else Decimal(str(val))
            except (InvalidOperation, ValueError, TypeError):
                return None
            return d if d.is_finite() else None

        intraday_loss_dec = _to_exact_decimal(intraday_loss_pct)
        trailing_dd_dec = _to_exact_decimal(trailing_drawdown_pct)

        mark_valid = current_mark_price is None or (math.isfinite(float(current_mark_price)) and float(current_mark_price) > 0.0)
        spread_valid = quote_spread_pct is None or (math.isfinite(float(quote_spread_pct)) and float(quote_spread_pct) >= 0.0)
        risk_inputs_finite = (
            math.isfinite(float(current_cash))
            and math.isfinite(float(portfolio_equity))
            and math.isfinite(float(current_position_qty))
            and math.isfinite(float(latest_quote_age_seconds))
            and intraday_loss_dec is not None
            and trailing_dd_dec is not None
            and math.isfinite(float(pending_buy_qty))
            and math.isfinite(float(pending_buy_notional))
            and math.isfinite(float(slippage_buffer_pct))
            and mark_valid
            and spread_valid
        )
        checks["valid_account_inputs"] = (
            risk_inputs_finite
            and float(current_cash) >= 0.0
            and float(portfolio_equity) > 0.0
            and float(current_position_qty) >= 0.0
            and float(latest_quote_age_seconds) >= 0.0
            and float(pending_buy_qty) >= 0.0
            and float(pending_buy_notional) >= 0.0
            and intraday_loss_dec is not None
            and intraday_loss_dec >= Decimal("0")
            and trailing_dd_dec is not None
            and trailing_dd_dec >= Decimal("0")
            and float(slippage_buffer_pct) >= 0.0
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

        # Compute conservative worst-case notional for BUY orders
        if order.order_type == OrderType.LIMIT and order.limit_price is not None and math.isfinite(float(order.limit_price)) and float(order.limit_price) > 0.0:
            new_order_worst_notional = float(order.quantity) * float(order.limit_price)
        elif current_mark_price is not None and math.isfinite(float(current_mark_price)) and float(current_mark_price) > 0.0:
            new_order_worst_notional = float(order.quantity) * float(current_mark_price) * (1.0 + max(0.0, float(slippage_buffer_pct)))
        else:
            new_order_worst_notional = float("nan")

        # Interlock 4: Cash-Only & No-Short-Sale Guard (deduct pending buy reserves)
        cash_only_ok = True
        if self.policy.cash_only_enforced:
            available_cash = max(0.0, float(current_cash) - float(pending_buy_notional)) if risk_inputs_finite else 0.0
            cash_only_ok, cash_msg = self.cash_guard.verify_order_compliance(
                order,
                available_cash,
                current_position_qty,
                estimated_cost=new_order_worst_notional if order.action == OrderAction.BUY else None,
            )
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
        checks["quote_fresh"] = math.isfinite(latest_quote_age_seconds) and 0.0 <= latest_quote_age_seconds <= self.policy.quote_freshness_seconds
        if not checks["quote_fresh"]:
            veto_reasons.append(
                f"VETO: Stale quote ({latest_quote_age_seconds:.1f}s > {self.policy.quote_freshness_seconds:.1f}s limit)."
            )

        if quote_spread_pct is not None:
            checks["spread_ok"] = math.isfinite(quote_spread_pct) and 0.0 <= quote_spread_pct <= 0.02
            if not checks["spread_ok"]:
                veto_reasons.append(f"VETO: Excessive quote spread ({quote_spread_pct:.2%} > 2.00%).")

        # Interlock 7: Restrictive Feed Limit-Order Requirement (IEX or unknown feed forbids MARKET orders)
        feed_norm = str(active_feed or "unknown").strip().lower()
        iex_ok = True
        if feed_norm in ("iex", "unknown", "") and self.policy.iex_limit_orders_only and order.order_type == OrderType.MARKET:
            iex_ok = False
            veto_reasons.append(f"VETO: MARKET orders prohibited on feed '{feed_norm}'. Must use LIMIT order.")
        checks["iex_limit_only_ok"] = iex_ok

        # Interlock 8: Single Order Size / Notional Cap
        notional_ok = math.isfinite(new_order_worst_notional) and new_order_worst_notional <= self.policy.max_order_notional
        checks["order_notional_ok"] = notional_ok
        if not notional_ok:
            veto_reasons.append(
                f"VETO: Order notional ${new_order_worst_notional:,.2f} exceeds cap of ${self.policy.max_order_notional:,.2f}."
            )

        # Interlock 9: Single Stock Projected Portfolio Concentration
        # V_current = q_current * P_mark; V_projected = V_current + V_pending_buys + V_new_order_worst
        conc_ok = True
        if order.action == OrderAction.BUY and portfolio_equity > 0 and risk_inputs_finite:
            if float(current_position_qty) > 0.0:
                if current_mark_price is None or not math.isfinite(float(current_mark_price)) or float(current_mark_price) <= 0.0:
                    conc_ok = False
                    veto_reasons.append("VETO: Missing or invalid current mark price for existing holding concentration check.")
                    v_current = 0.0
                else:
                    v_current = float(current_position_qty) * float(current_mark_price)
            else:
                v_current = 0.0

            if not math.isfinite(new_order_worst_notional):
                conc_ok = False
                veto_reasons.append("VETO: Cannot compute worst-case order notional for concentration check.")
            elif conc_ok:
                v_projected = v_current + float(pending_buy_notional) + new_order_worst_notional
                concentration_pct = v_projected / float(portfolio_equity)
                if concentration_pct > self.policy.max_position_pct:
                    conc_ok = False
                    veto_reasons.append(
                        f"VETO: Projected position concentration {concentration_pct:.2%} "
                        f"(existing=${v_current:,.2f}, pending=${pending_buy_notional:,.2f}, new=${new_order_worst_notional:,.2f}) "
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

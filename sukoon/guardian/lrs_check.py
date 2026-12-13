"""
Project Sukoon — Cash-Only & Short-Sale Guard
Programmatically enforces cash-only (no margin borrowing) and long-only (no short selling)
paper-trading account rules. Note: Technical paper-trading controls do not by themselves
constitute legal or regulatory compliance verification under RBI LRS or FEMA.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Tuple, Union
from sukoon.orders.models import Order, OrderAction, OrderType


def _to_dec(val: Union[float, int, Decimal, str]) -> Decimal | None:
    if isinstance(val, bool):
        return None
    try:
        d = val if isinstance(val, Decimal) else Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


class CashOnlyShortSaleGuard:
    """Enforces deterministic cash-only and no-short-sale account guardrails."""

    @staticmethod
    def verify_order_compliance(
        order: Order,
        current_cash: Union[float, int, Decimal],
        current_positions_qty: Union[float, int, Decimal],
        estimated_cost: Union[float, int, Decimal, None] = None,
    ) -> Tuple[bool, str]:
        cash_dec = _to_dec(current_cash)
        pos_dec = _to_dec(current_positions_qty)
        qty_dec = _to_dec(order.quantity)
        if cash_dec is None or pos_dec is None or qty_dec is None:
            return False, "POLICY VETO: Non-finite cash, position, or order quantity."

        # Rule 1: No Short Selling
        if order.action == OrderAction.SELL:
            if qty_dec > pos_dec:
                return False, (
                    f"CASH-ONLY VETO: Short selling prohibited. Attempting to sell {order.quantity} shares "
                    f"with only {current_positions_qty} shares in custody."
                )

        # Rule 2: Cash-Only Basis (No Margin Borrowing)
        if order.action == OrderAction.BUY:
            if estimated_cost is not None:
                est_cost_dec = _to_dec(estimated_cost)
            elif order.order_type == OrderType.LIMIT and order.limit_price is not None:
                lp_dec = _to_dec(order.limit_price)
                est_cost_dec = (qty_dec * lp_dec) if lp_dec is not None else None
            else:
                return False, "CASH-ONLY VETO: Missing conservative worst-case notional for BUY order."
            if est_cost_dec is None or est_cost_dec <= Decimal("0"):
                return False, "CASH-ONLY VETO: Invalid or non-finite BUY order notional."
            if est_cost_dec > cash_dec:
                return False, (
                    f"CASH-ONLY VETO: Margin borrowing prohibited. Required cash: ${float(est_cost_dec):,.2f}, "
                    f"Available cash: ${float(cash_dec):,.2f}."
                )

        return True, "CASH_ONLY_POLICY_PASSED"


# Backward-compatible alias for legacy imports
LRSComplianceChecker = CashOnlyShortSaleGuard

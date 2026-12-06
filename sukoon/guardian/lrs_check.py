"""
Project Sukoon — Cash-Only & Short-Sale Guard
Programmatically enforces cash-only (no margin borrowing) and long-only (no short selling)
paper-trading account rules. Note: Technical paper-trading controls do not by themselves
constitute legal or regulatory compliance verification under RBI LRS or FEMA.
"""
from __future__ import annotations

import math
from typing import Tuple
from sukoon.orders.models import Order, OrderAction, OrderType


class CashOnlyShortSaleGuard:
    """Enforces deterministic cash-only and no-short-sale account guardrails."""

    @staticmethod
    def verify_order_compliance(
        order: Order,
        current_cash: float,
        current_positions_qty: float,
        estimated_cost: float | None = None,
    ) -> Tuple[bool, str]:
        if not (math.isfinite(current_cash) and math.isfinite(current_positions_qty) and math.isfinite(order.quantity)):
            return False, "POLICY VETO: Non-finite cash, position, or order quantity."

        # Rule 1: No Short Selling
        if order.action == OrderAction.SELL:
            if order.quantity > current_positions_qty:
                return False, (
                    f"CASH-ONLY VETO: Short selling prohibited. Attempting to sell {order.quantity} shares "
                    f"with only {current_positions_qty} shares in custody."
                )

        # Rule 2: Cash-Only Basis (No Margin Borrowing)
        if order.action == OrderAction.BUY:
            if estimated_cost is not None:
                est_cost = estimated_cost
            elif order.order_type == OrderType.LIMIT and order.limit_price is not None:
                est_cost = order.quantity * order.limit_price
            else:
                return False, "CASH-ONLY VETO: Missing conservative worst-case notional for BUY order."
            if not math.isfinite(est_cost) or est_cost <= 0.0:
                return False, "CASH-ONLY VETO: Invalid or non-finite BUY order notional."
            if est_cost > current_cash:
                return False, (
                    f"CASH-ONLY VETO: Margin borrowing prohibited. Required cash: ${est_cost:,.2f}, "
                    f"Available cash: ${current_cash:,.2f}."
                )

        return True, "CASH_ONLY_POLICY_PASSED"


# Backward-compatible alias for legacy imports
LRSComplianceChecker = CashOnlyShortSaleGuard

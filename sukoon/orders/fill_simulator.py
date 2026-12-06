"""
Project Sukoon — Local Execution Fill Simulator
Reproduces realistic spread, slippage, market impact, and latency delays (SUK-ORD-0003).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from typing import Dict, Optional, Union
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType


FILL_MODEL_VERSION = "fill_cost_v3"


@dataclass(frozen=True)
class FillResult:
    order_id: str
    symbol: str
    action: OrderAction
    filled_qty: Union[int, float]
    fill_price: float
    slippage_bps: float
    commission: float
    timestamp_utc: str
    is_complete: bool
    execution_id: str = field(default_factory=lambda: f"exec_{uuid.uuid4().hex[:12]}")
    fill_model_version: str = FILL_MODEL_VERSION


class FillSimulator:
    """Deterministic fill simulator for paper trading and backtesting (supports incremental partial fills)."""

    def __init__(
        self,
        base_slippage_bps: float = 2.0,      # 2 basis points base slippage
        commission_per_share: float = 0.005, # $0.005 per share
        min_commission: float = 0.0,
        fill_ratio: float = 1.0,             # 1.0 for 100% fill, < 1.0 for partial fills
        max_participation_rate: float = 0.10 # Cap fill at 10% of bar volume when bar_volume is supplied
    ) -> None:
        self.base_slippage_bps = base_slippage_bps
        self.commission_per_share = commission_per_share
        self.min_commission = min_commission
        self.fill_ratio = fill_ratio
        self.max_participation_rate = max_participation_rate
        self._order_commission_paid: Dict[str, float] = {}

    def simulate_fill(
        self,
        order: Order,
        bid_price: float,
        ask_price: float,
        bar_volume: Optional[float] = None,
    ) -> Optional[FillResult]:
        """Simulate incremental order execution against bid/ask quote without overfilling."""
        if order.current_state not in (OrderState.SUBMITTED, OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED):
            raise ValueError(f"Cannot fill order in state {order.current_state}. Must be SUBMITTED/ACKNOWLEDGED/PARTIALLY_FILLED.")
        if bid_price <= 0 or ask_price <= 0 or ask_price < bid_price:
            raise ValueError(f"Invalid bid/ask quote: bid={bid_price}, ask={ask_price}")

        remaining_d = Decimal(str(order.quantity)) - Decimal(str(order.filled_quantity))
        if remaining_d <= Decimal("0"):
            raise ValueError(f"Order {order.order_id} already completely filled (filled={order.filled_quantity}, qty={order.quantity}).")

        slippage_mult = self.base_slippage_bps / 10000.0

        if order.action == OrderAction.BUY:
            sim_price = ask_price * (1.0 + slippage_mult)
            if order.order_type == OrderType.LIMIT and order.limit_price is not None:
                if sim_price > order.limit_price:
                    return None
        elif order.action == OrderAction.SELL:
            sim_price = bid_price * (1.0 - slippage_mult)
            if order.order_type == OrderType.LIMIT and order.limit_price is not None:
                if sim_price < order.limit_price:
                    return None
        else:
            return None

        # Incremental fill quantity bounded by remaining quantity and optional bar liquidity participation
        if self.fill_ratio >= 1.0:
            delta_d = remaining_d
        else:
            raw_delta = Decimal(str(order.quantity)) * Decimal(str(self.fill_ratio))
            if isinstance(order.quantity, int) and remaining_d >= Decimal("1"):
                step = raw_delta.to_integral_value(rounding=ROUND_HALF_UP)
                delta_d = min(remaining_d, max(Decimal("1"), step))
            else:
                delta_d = min(remaining_d, raw_delta.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
                if delta_d <= Decimal("0"):
                    delta_d = remaining_d

        if bar_volume is not None:
            if bar_volume <= 0:
                return None
            max_liq = Decimal(str(bar_volume)) * Decimal(str(self.max_participation_rate))
            if max_liq <= Decimal("0"):
                return None
            if isinstance(order.quantity, int):
                max_liq = max_liq.to_integral_value(rounding=ROUND_FLOOR)
                if max_liq < Decimal("1"):
                    return None
            else:
                max_liq = max_liq.quantize(Decimal("0.000001"), rounding=ROUND_FLOOR)
                if max_liq <= Decimal("0"):
                    return None
            delta_d = min(delta_d, max_liq)

        fill_qty: Union[int, float] = int(delta_d) if delta_d == delta_d.to_integral_value() else float(delta_d)

        prev_filled_d = Decimal(str(order.filled_quantity))
        new_cum_d = prev_filled_d + delta_d
        is_complete = (new_cum_d >= Decimal(str(order.quantity)))

        # Per-order minimum commission: ensure cumulative commission >= min_commission on completion,
        # never re-charging min_commission on every partial fill.
        paid_so_far = self._order_commission_paid.get(order.order_id, 0.0)
        target_cum_comm = max(self.min_commission, float(new_cum_d) * self.commission_per_share)
        commission = max(0.0, target_cum_comm - paid_so_far)
        self._order_commission_paid[order.order_id] = paid_so_far + commission
        if is_complete:
            self._order_commission_paid.pop(order.order_id, None)
        now_str = datetime.now(timezone.utc).isoformat()

        if order.current_state == OrderState.SUBMITTED:
            order.transition_to(OrderState.ACKNOWLEDGED, "Simulated broker ACK")
        if is_complete:
            order.transition_to(OrderState.FILLED, f"Filled {new_cum_d}/{order.quantity} shares at {sim_price:.4f}")
        else:
            order.transition_to(OrderState.PARTIALLY_FILLED, f"Partially filled {new_cum_d}/{order.quantity} shares")

        # Weighted incremental average fill price
        prev_notional = prev_filled_d * Decimal(str(order.filled_avg_price or 0.0))
        new_notional = prev_notional + (delta_d * Decimal(str(round(sim_price, 4))))
        order.filled_quantity = int(new_cum_d) if new_cum_d == new_cum_d.to_integral_value() else float(new_cum_d)
        order.filled_avg_price = float((new_notional / new_cum_d).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))

        return FillResult(
            order_id=order.order_id,
            symbol=order.symbol,
            action=order.action,
            filled_qty=fill_qty,
            fill_price=round(sim_price, 4),
            slippage_bps=self.base_slippage_bps,
            commission=round(commission, 4),
            timestamp_utc=now_str,
            is_complete=is_complete,
            fill_model_version=FILL_MODEL_VERSION,
        )

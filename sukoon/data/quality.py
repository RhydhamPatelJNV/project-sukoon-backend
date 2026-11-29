"""
Project Sukoon — Data Quality State Machine
Validates quote and bar integrity, flags outliers, and isolates suspect data into quarantine.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional


class DataQualityStatus(str, Enum):
    UNVALIDATED = "UNVALIDATED"
    VALIDATED = "VALIDATED"
    SUSPECT = "SUSPECT"
    QUARANTINED = "QUARANTINED"


class DataQualityEngine:
    """Deterministic data quality validator complying with G01 roles."""

    def __init__(
        self,
        max_quote_spread_pct: float = 0.10,  # 10% spread limit
        max_single_tick_jump_pct: float = 0.20,  # 20% single tick anomaly
        stale_threshold_seconds: float = 30.0
    ) -> None:
        self.max_quote_spread_pct = max_quote_spread_pct
        self.max_single_tick_jump_pct = max_single_tick_jump_pct
        self.stale_threshold_seconds = stale_threshold_seconds
        self.quotes_validated_count: int = 0
        self.bars_validated_count: int = 0
        self.quarantined_count: int = 0
        self.latency_samples: List[float] = []

    def record_latency(self, latency_ms: float) -> None:
        self.latency_samples.append(latency_ms)
        if len(self.latency_samples) > 100:
            self.latency_samples.pop(0)

    def get_report(self) -> Dict[str, Any]:
        avg_lat = round(sum(self.latency_samples) / len(self.latency_samples), 1) if self.latency_samples else 0.0
        return {
            "active_feed": "iex",
            "feed_caveat": "IEX_PARTIAL_MARKET_VOLUME (Alpaca Basic Tier)",
            "quotes_validated_today": self.quotes_validated_count,
            "bars_validated_today": self.bars_validated_count,
            "quarantined_items_count": self.quarantined_count,
            "average_latency_ms": avg_lat
        }

    def validate_quote(
        self,
        bid_price: float,
        ask_price: float,
        bid_size: int,
        ask_size: int,
        prev_close: Optional[float] = None
    ) -> tuple[DataQualityStatus, List[str]]:
        self.quotes_validated_count += 1
        reasons: List[str] = []

        if bid_price <= 0 or ask_price <= 0:
            reasons.append("Non-positive bid/ask price")
            self.quarantined_count += 1
            return DataQualityStatus.QUARANTINED, reasons

        if bid_price > ask_price:
            reasons.append(f"Inverted market: bid ({bid_price}) > ask ({ask_price})")
            return DataQualityStatus.SUSPECT, reasons

        spread = ask_price - bid_price
        mid = (ask_price + bid_price) / 2.0
        spread_pct = spread / mid

        if spread_pct > self.max_quote_spread_pct:
            reasons.append(f"Excessive spread: {spread_pct:.2%} exceeds {self.max_quote_spread_pct:.2%}")
            return DataQualityStatus.SUSPECT, reasons

        if prev_close and prev_close > 0:
            jump_pct = abs(mid - prev_close) / prev_close
            if jump_pct > self.max_single_tick_jump_pct:
                reasons.append(f"Price discontinuity: {jump_pct:.2%} jump from previous price {prev_close}")
                return DataQualityStatus.SUSPECT, reasons

        if bid_size < 0 or ask_size < 0:
            reasons.append("Negative quote sizes")
            self.quarantined_count += 1
            return DataQualityStatus.QUARANTINED, reasons

        return DataQualityStatus.VALIDATED, ["Quote passes all deterministic checks"]

    def validate_bar(
        self,
        open_p: float,
        high_p: float,
        low_p: float,
        close_p: float,
        volume: int
    ) -> tuple[DataQualityStatus, List[str]]:
        self.bars_validated_count += 1
        reasons: List[str] = []

        # High must be the highest, Low the lowest
        if not (low_p <= open_p <= high_p and low_p <= close_p <= high_p):
            reasons.append(f"OHLC envelope violation: O={open_p}, H={high_p}, L={low_p}, C={close_p}")
            self.quarantined_count += 1
            return DataQualityStatus.QUARANTINED, reasons

        if any(p <= 0 for p in [open_p, high_p, low_p, close_p]):
            reasons.append("Non-positive bar price detected")
            self.quarantined_count += 1
            return DataQualityStatus.QUARANTINED, reasons

        if volume < 0:
            reasons.append(f"Negative volume: {volume}")
            self.quarantined_count += 1
            return DataQualityStatus.QUARANTINED, reasons

        return DataQualityStatus.VALIDATED, ["Bar passes OHLC integrity check"]

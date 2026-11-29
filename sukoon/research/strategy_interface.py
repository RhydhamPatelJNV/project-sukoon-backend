"""
Project Sukoon — Shared Deterministic Strategy Contract
Guarantees differential parity between BacktestEngine and AutonomousTrader live/paper execution.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class StrategySignal:
    action: str  # "BUY", "SELL", or "HOLD"
    reason: str
    rsi: float
    fast_ema: float
    slow_ema: float


def compute_rsi_series(closes: List[float], period: int = 14) -> List[float]:
    rsis = [50.0] * len(closes)
    if len(closes) < period + 1:
        return rsis
    for idx in range(period, len(closes)):
        gains = []
        losses = []
        for j in range(idx - period + 1, idx + 1):
            diff = closes[j] - closes[j - 1]
            gains.append(diff if diff > 0 else 0.0)
            losses.append(abs(diff) if diff < 0 else 0.0)
        avg_g = sum(gains) / period
        avg_l = sum(losses) / period
        rsis[idx] = 100.0 if avg_l == 0 else round(100.0 - (100.0 / (1.0 + (avg_g / avg_l))), 2)
    return rsis


def compute_ema_series(closes: List[float], period: int) -> List[float]:
    if not closes:
        return []
    mult = 2.0 / (period + 1.0)
    emas = [closes[0]]
    for p in closes[1:]:
        emas.append((p - emas[-1]) * mult + emas[-1])
    return emas


class StrategyContract:
    """Single canonical entry/exit evaluation shared by backtesting and AutonomousTrader."""

    @staticmethod
    def evaluate_entry(
        factor_type: str,
        closes: List[float],
        highs: List[float],
        lows: List[float],
        idx: int,
        params: Dict[str, Any],
        fast_ema: float,
        slow_ema: float,
        rsi: float,
    ) -> StrategySignal:
        fam = (factor_type or "MOMENTUM").upper()
        rsi_oversold = float(params.get("oversold_threshold", 32.0))
        overbought = float(params.get("overbought_threshold", 70.0))
        atr_period = int(params.get("atr_period", 14))
        expansion_mult = float(params.get("expansion_multiplier", 1.5))

        buy_signal = False
        reason = "HOLD"

        if fam == "MOMENTUM":
            buy_signal = fast_ema > slow_ema and 48.0 < rsi < 65.0
            if buy_signal:
                reason = f"Momentum Golden Cross (EMA {fast_ema:.2f} > {slow_ema:.2f}, RSI={rsi:.1f})"
        elif fam == "MEAN_REVERSION":
            buy_signal = rsi < rsi_oversold
            if buy_signal:
                reason = f"Mean Reversion Oversold (RSI={rsi:.1f} < {rsi_oversold:.1f})"
        elif fam == "VOLATILITY_BREAKOUT":
            if idx >= 1 and len(highs) > idx and len(lows) > idx:
                ranges = [highs[k] - lows[k] for k in range(max(0, idx - atr_period), idx)]
                avg_rng = (sum(ranges) / len(ranges)) if ranges else 0.0
                curr_rng = highs[idx] - lows[idx]
                buy_signal = avg_rng > 0 and curr_rng > (expansion_mult * avg_rng) and closes[idx] > highs[idx - 1]
                if buy_signal:
                    reason = f"Volatility Breakout (Range {curr_rng:.2f} > {expansion_mult}x ATR {avg_rng:.2f})"
        elif fam == "REGIME_ALPHA":
            buy_signal = closes[idx] > slow_ema and fast_ema > slow_ema and rsi < overbought
            if buy_signal:
                reason = f"Regime Alpha Uptrend (Close > Slow EMA {slow_ema:.2f}, RSI={rsi:.1f})"

        return StrategySignal(
            action="BUY" if buy_signal else "HOLD",
            reason=reason,
            rsi=rsi,
            fast_ema=fast_ema,
            slow_ema=slow_ema,
        )

    @staticmethod
    def evaluate_exit(
        factor_type: str,
        current_price: float,
        entry_price: float,
        params: Dict[str, Any],
        fast_ema: float,
        slow_ema: float,
        rsi: float,
    ) -> StrategySignal:
        fam = (factor_type or "MOMENTUM").upper()
        tp = float(params.get("take_profit_pct", 2.2)) / 100.0
        sl = float(params.get("stop_loss_pct", 1.2)) / 100.0
        overbought = float(params.get("overbought_threshold", 70.0))

        unrealized = ((current_price - entry_price) / entry_price) if entry_price > 0 else 0.0
        reason = "HOLD"
        sell_signal = False

        if unrealized >= tp:
            sell_signal = True
            reason = f"Take profit target reached (+{unrealized*100:.2f}%)"
        elif unrealized <= -sl:
            sell_signal = True
            reason = f"Stop loss triggered ({unrealized*100:.2f}%)"
        elif fam == "MEAN_REVERSION" and rsi > overbought:
            sell_signal = True
            reason = f"Mean reversion overbought exit (RSI={rsi:.1f} > {overbought:.1f})"
        elif fam == "MOMENTUM" and fast_ema < slow_ema:
            sell_signal = True
            reason = f"Momentum death cross exit (EMA {fast_ema:.2f} < {slow_ema:.2f})"

        return StrategySignal(
            action="SELL" if sell_signal else "HOLD",
            reason=reason,
            rsi=rsi,
            fast_ema=fast_ema,
            slow_ema=slow_ema,
        )

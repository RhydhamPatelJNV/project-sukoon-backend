"""
Project Sukoon — Deterministic Backtest Engine & Performance Metrics (G09, Section 12)
Computes Sharpe, Sortino, Calmar, Max Drawdown, Win Rate, Profit Factor, Expectancy,
and executes chronological, leak-free historical bar backtests with slippage & spread.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
import numpy as np


@dataclass(frozen=True)
class BacktestMetrics:
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    total_return_pct: float
    annualized_return_pct: float
    annualized_volatility_pct: float
    sharpe_ratio: float
    max_drawdown_pct: float
    profit_factor: float
    skewness: float
    kurtosis: float
    sortino_ratio: float = 0.0
    calmar_ratio: float = 0.0
    expectancy: float = 0.0


def _compute_rsi_series(closes: List[float], period: int = 14) -> List[float]:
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


def _compute_ema_series(closes: List[float], period: int) -> List[float]:
    if not closes:
        return []
    mult = 2.0 / (period + 1.0)
    emas = [closes[0]]
    for p in closes[1:]:
        emas.append((p - emas[-1]) * mult + emas[-1])
    return emas


class BacktestEngine:
    """Calculates backtest performance metrics deterministically and executes leak-free backtests."""

    @staticmethod
    def calculate_metrics(trade_returns: List[float], annualization_factor: float = 252.0) -> BacktestMetrics:
        if not trade_returns or len(trade_returns) < 2:
            return BacktestMetrics(
                total_trades=len(trade_returns),
                winning_trades=0,
                losing_trades=0,
                win_rate=0.0,
                total_return_pct=0.0,
                annualized_return_pct=0.0,
                annualized_volatility_pct=0.0,
                sharpe_ratio=0.0,
                max_drawdown_pct=0.0,
                profit_factor=0.0,
                skewness=0.0,
                kurtosis=3.0,
                sortino_ratio=0.0,
                calmar_ratio=0.0,
                expectancy=0.0,
            )

        returns = np.array(trade_returns, dtype=np.float64)
        total_trades = len(returns)
        winning = int(np.sum(returns > 0))
        losing = int(np.sum(returns < 0))
        win_rate = winning / total_trades if total_trades > 0 else 0.0

        # Cumulative equity curve
        cum_equity = np.cumprod(1.0 + returns)
        total_return = float(cum_equity[-1] - 1.0)

        # Max Drawdown
        running_max = np.maximum.accumulate(cum_equity)
        drawdowns = (cum_equity - running_max) / running_max
        max_dd = float(np.min(drawdowns)) if len(drawdowns) > 0 else 0.0

        # Annualized metrics
        mean_ret = float(np.mean(returns))
        std_ret = float(np.std(returns, ddof=1)) if len(returns) > 1 else 1e-6
        ann_ret = mean_ret * annualization_factor
        ann_vol = std_ret * math.sqrt(annualization_factor)
        sharpe = (ann_ret / ann_vol) if ann_vol > 0 else 0.0

        # Sortino ratio (downside deviation only)
        downside = returns[returns < 0]
        downside_std = float(np.std(downside, ddof=1)) if len(downside) > 1 else (abs(float(downside[0])) if len(downside) == 1 else 1e-6)
        ann_downside_vol = downside_std * math.sqrt(annualization_factor)
        sortino = (ann_ret / ann_downside_vol) if ann_downside_vol > 0 else 0.0

        # Calmar ratio
        abs_max_dd = abs(max_dd)
        calmar = (ann_ret / abs_max_dd) if abs_max_dd > 1e-6 else 0.0

        # Profit factor & Expectancy
        gross_profit = float(np.sum(returns[returns > 0])) if winning > 0 else 0.0
        gross_loss = float(abs(np.sum(returns[returns < 0]))) if losing > 0 else 1e-6
        profit_factor = gross_profit / gross_loss

        avg_win = (gross_profit / winning) if winning > 0 else 0.0
        avg_loss = (gross_loss / losing) if losing > 0 else 0.0
        expectancy = (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss)

        # Higher moments (Skewness & Kurtosis for Deflated Sharpe)
        norm_ret = (returns - mean_ret) / std_ret if std_ret > 0 else returns
        skewness = float(np.mean(norm_ret ** 3))
        kurtosis = float(np.mean(norm_ret ** 4))

        return BacktestMetrics(
            total_trades=total_trades,
            winning_trades=winning,
            losing_trades=losing,
            win_rate=round(win_rate, 4),
            total_return_pct=round(total_return, 4),
            annualized_return_pct=round(ann_ret, 4),
            annualized_volatility_pct=round(ann_vol, 4),
            sharpe_ratio=round(sharpe, 4),
            max_drawdown_pct=round(abs_max_dd, 4),
            profit_factor=round(profit_factor, 4),
            skewness=round(skewness, 4),
            kurtosis=round(kurtosis, 4),
            sortino_ratio=round(sortino, 4),
            calmar_ratio=round(calmar, 4),
            expectancy=round(expectancy, 6),
        )

    @classmethod
    def run_historical_backtest(
        cls,
        bars: List[Dict[str, Any]],
        fast_period: int = 9,
        slow_period: int = 21,
        rsi_period: int = 14,
        rsi_oversold: float = 32.0,
        take_profit_pct: float = 2.2,
        stop_loss_pct: float = 1.2,
        slippage_bps: float = 5.0,
    ) -> Dict[str, Any]:
        """
        Executes a strict chronological, leak-free backtest on genuine OHLCV bars (Section 12.1 & 12.2).
        Signals evaluated at bar[i] close enter at bar[i+1] open with adverse slippage.
        """
        if not bars or len(bars) < max(slow_period, rsi_period) + 5:
            return {
                "trade_returns": [],
                "in_sample_returns": [],
                "out_of_sample_returns": [],
                "metrics": cls.calculate_metrics([]),
                "information_cutoff_utc": bars[-1].get("timestamp_utc", "") if bars else "",
            }

        ordered = sorted(bars, key=lambda b: b.get("timestamp_utc", ""))
        closes = [float(b["close"]) for b in ordered]
        rsis = _compute_rsi_series(closes, period=rsi_period)
        fast_emas = _compute_ema_series(closes, period=fast_period)
        slow_emas = _compute_ema_series(closes, period=slow_period)

        slip = slippage_bps / 10000.0
        tp = take_profit_pct / 100.0
        sl = stop_loss_pct / 100.0

        trade_returns: List[float] = []
        in_position = False
        entry_price = 0.0
        start_idx = max(slow_period, rsi_period)

        for i in range(start_idx, len(ordered) - 1):
            next_open = float(ordered[i + 1]["open"])
            if next_open <= 0:
                continue

            if not in_position:
                buy_signal = (rsis[i] < rsi_oversold) or (fast_emas[i] > slow_emas[i] and 48.0 < rsis[i] < 65.0)
                if buy_signal:
                    entry_price = next_open * (1.0 + slip)
                    in_position = True
            else:
                curr_close = closes[i]
                unrealized = (curr_close - entry_price) / entry_price
                if unrealized >= tp or unrealized <= -sl or rsis[i] > 72.0:
                    exit_price = next_open * (1.0 - slip)
                    net_ret = (exit_price - entry_price) / entry_price
                    trade_returns.append(round(net_ret, 6))
                    in_position = False
                    entry_price = 0.0

        split_idx = int(len(trade_returns) * 0.6)
        return {
            "trade_returns": trade_returns,
            "in_sample_returns": trade_returns[:split_idx],
            "out_of_sample_returns": trade_returns[split_idx:],
            "metrics": cls.calculate_metrics(trade_returns),
            "information_cutoff_utc": ordered[-1].get("timestamp_utc", ""),
        }

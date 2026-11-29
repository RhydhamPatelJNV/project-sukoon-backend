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

from sukoon.research.strategy_interface import (
    StrategyContract,
    compute_ema_series,
    compute_rsi_series,
)


@dataclass(frozen=True)
class TradeStatistics:
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    profit_factor: float
    expectancy: float
    avg_win: float
    avg_loss: float


@dataclass(frozen=True)
class PortfolioPeriodMetrics:
    sample_count: int
    total_return_pct: float
    cagr_pct: float
    periodic_volatility_pct: float
    annualized_volatility_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    max_drawdown_pct: float
    skewness: float
    kurtosis: float
    evidence_status: str = "SUFFICIENT_EVIDENCE"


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
    cagr_pct: float = 0.0
    evidence_status: str = "SUFFICIENT_EVIDENCE"
    trade_stats: Optional[TradeStatistics] = None
    period_metrics: Optional[PortfolioPeriodMetrics] = None


def _compute_rsi_series(closes: List[float], period: int = 14) -> List[float]:
    return compute_rsi_series(closes, period=period)


def _compute_ema_series(closes: List[float], period: int) -> List[float]:
    return compute_ema_series(closes, period=period)


class BacktestEngine:
    """Calculates backtest performance metrics deterministically and executes leak-free backtests."""

    @staticmethod
    def calculate_metrics(
        trade_returns: List[float],
        annualization_factor: float = 252.0,
        periodic_returns: Optional[List[float]] = None,
    ) -> BacktestMetrics:
        t_arr = np.array(trade_returns or [], dtype=np.float64)
        total_trades = int(len(t_arr))
        winning = int(np.sum(t_arr > 0)) if total_trades > 0 else 0
        losing = int(np.sum(t_arr < 0)) if total_trades > 0 else 0
        win_rate = (winning / total_trades) if total_trades > 0 else 0.0

        gross_profit = float(np.sum(t_arr[t_arr > 0])) if winning > 0 else 0.0
        gross_loss = float(abs(np.sum(t_arr[t_arr < 0]))) if losing > 0 else 1e-6
        profit_factor = (gross_profit / gross_loss) if (winning > 0 or losing > 0) else 0.0
        avg_win = (gross_profit / winning) if winning > 0 else 0.0
        avg_loss = (gross_loss / losing) if losing > 0 else 0.0
        expectancy = (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss) if total_trades > 0 else 0.0

        trade_stats = TradeStatistics(
            total_trades=total_trades,
            winning_trades=winning,
            losing_trades=losing,
            win_rate=round(win_rate, 4),
            profit_factor=round(profit_factor, 4),
            expectancy=round(expectancy, 6),
            avg_win=round(avg_win, 6),
            avg_loss=round(avg_loss, 6),
        )

        # Periodic portfolio returns are the authoritative basis for CAGR/Sharpe/Sortino/Calmar/MDD
        series_src = periodic_returns if (periodic_returns is not None and len(periodic_returns) >= 2) else trade_returns
        if not series_src or len(series_src) < 2:
            empty_pm = PortfolioPeriodMetrics(
                sample_count=len(series_src or []),
                total_return_pct=0.0,
                cagr_pct=0.0,
                periodic_volatility_pct=0.0,
                annualized_volatility_pct=0.0,
                sharpe_ratio=0.0,
                sortino_ratio=0.0,
                calmar_ratio=0.0,
                max_drawdown_pct=0.0,
                skewness=0.0,
                kurtosis=3.0,
                evidence_status="INSUFFICIENT_EVIDENCE",
            )
            return BacktestMetrics(
                total_trades=total_trades,
                winning_trades=winning,
                losing_trades=losing,
                win_rate=round(win_rate, 4),
                total_return_pct=0.0,
                annualized_return_pct=0.0,
                annualized_volatility_pct=0.0,
                sharpe_ratio=0.0,
                max_drawdown_pct=0.0,
                profit_factor=round(profit_factor, 4),
                skewness=0.0,
                kurtosis=3.0,
                sortino_ratio=0.0,
                calmar_ratio=0.0,
                expectancy=round(expectancy, 6),
                cagr_pct=0.0,
                evidence_status="INSUFFICIENT_EVIDENCE",
                trade_stats=trade_stats,
                period_metrics=empty_pm,
            )

        returns = np.array(series_src, dtype=np.float64)
        n_samples = len(returns)
        cum_equity = np.cumprod(1.0 + returns)
        total_return = float(cum_equity[-1] - 1.0)

        # Geometric CAGR over the observed period count
        years = max(n_samples / annualization_factor, 1.0 / annualization_factor)
        if cum_equity[-1] > 0:
            cagr = float((cum_equity[-1] ** (1.0 / years)) - 1.0)
        else:
            cagr = -1.0

        running_max = np.maximum.accumulate(cum_equity)
        drawdowns = (cum_equity - running_max) / running_max
        max_dd = float(np.min(drawdowns)) if len(drawdowns) > 0 else 0.0
        abs_max_dd = abs(max_dd)

        mean_ret = float(np.mean(returns))
        std_ret = float(np.std(returns, ddof=1)) if n_samples > 1 else 0.0
        ann_vol = std_ret * math.sqrt(annualization_factor)
        ann_ret_arith = mean_ret * annualization_factor
        sharpe = (ann_ret_arith / ann_vol) if ann_vol > 1e-9 else 0.0

        downside = returns[returns < 0]
        downside_std = float(np.std(downside, ddof=1)) if len(downside) > 1 else (abs(float(downside[0])) if len(downside) == 1 else 0.0)
        ann_downside_vol = downside_std * math.sqrt(annualization_factor)
        sortino = (ann_ret_arith / ann_downside_vol) if ann_downside_vol > 1e-9 else 0.0

        calmar = (cagr / abs_max_dd) if abs_max_dd > 1e-6 else 0.0

        norm_ret = (returns - mean_ret) / std_ret if std_ret > 1e-9 else np.zeros_like(returns)
        skewness = float(np.mean(norm_ret ** 3))
        kurtosis = float(np.mean(norm_ret ** 4)) if std_ret > 1e-9 else 3.0

        evidence_status = "SUFFICIENT_EVIDENCE" if (n_samples >= 20 and total_trades >= 5) else "INSUFFICIENT_EVIDENCE"
        period_metrics = PortfolioPeriodMetrics(
            sample_count=n_samples,
            total_return_pct=round(total_return, 4),
            cagr_pct=round(cagr, 4),
            periodic_volatility_pct=round(std_ret, 6),
            annualized_volatility_pct=round(ann_vol, 4),
            sharpe_ratio=round(sharpe, 4),
            sortino_ratio=round(sortino, 4),
            calmar_ratio=round(calmar, 4),
            max_drawdown_pct=round(abs_max_dd, 4),
            skewness=round(skewness, 4),
            kurtosis=round(kurtosis, 4),
            evidence_status=evidence_status,
        )

        return BacktestMetrics(
            total_trades=total_trades,
            winning_trades=winning,
            losing_trades=losing,
            win_rate=round(win_rate, 4),
            total_return_pct=round(total_return, 4),
            annualized_return_pct=round(cagr, 4),
            annualized_volatility_pct=round(ann_vol, 4),
            sharpe_ratio=round(sharpe, 4),
            max_drawdown_pct=round(abs_max_dd, 4),
            profit_factor=round(profit_factor, 4),
            skewness=round(skewness, 4),
            kurtosis=round(kurtosis, 4),
            sortino_ratio=round(sortino, 4),
            calmar_ratio=round(calmar, 4),
            expectancy=round(expectancy, 6),
            cagr_pct=round(cagr, 4),
            evidence_status=evidence_status,
            trade_stats=trade_stats,
            period_metrics=period_metrics,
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
        factor_type: str = "MOMENTUM",
        parameters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Executes a strict chronological, leak-free backtest using the actual strategy family rules (Section 13).
        Signals evaluated at bar[i] close enter at bar[i+1] open with adverse slippage.
        """
        fam = factor_type.upper()
        supported_families = {"MOMENTUM", "MEAN_REVERSION", "VOLATILITY_BREAKOUT", "REGIME_ALPHA"}
        if fam not in supported_families:
            raise ValueError(f"Strategy family '{factor_type}' is not implemented in deterministic backtester.")

        params = parameters or {}
        fast_period = int(params.get("fast_period", fast_period))
        slow_period = int(params.get("slow_period", slow_period))
        rsi_period = int(params.get("rsi_period", rsi_period))
        rsi_oversold = float(params.get("oversold_threshold", params.get("rsi_threshold", rsi_oversold)))
        overbought = float(params.get("overbought_threshold", 72.0))
        atr_period = int(params.get("atr_period", 14))
        expansion_mult = float(params.get("expansion_mult", 1.8))
        take_profit_pct = float(params.get("take_profit_pct", take_profit_pct))
        stop_loss_pct = float(params.get("stop_loss_pct", stop_loss_pct))

        start_idx = max(slow_period, rsi_period, atr_period)
        if not bars or len(bars) < start_idx + 5:
            return {
                "factor_type": fam,
                "trade_returns": [],
                "periodic_returns": [],
                "in_sample_returns": [],
                "out_of_sample_returns": [],
                "metrics": cls.calculate_metrics([]),
                "information_cutoff_utc": bars[-1].get("timestamp_utc", "") if bars else "",
            }

        ordered = sorted(bars, key=lambda b: b.get("timestamp_utc", ""))
        closes = [float(b["close"]) for b in ordered]
        highs = [float(b["high"]) for b in ordered]
        lows = [float(b["low"]) for b in ordered]
        rsis = _compute_rsi_series(closes, period=rsi_period)
        fast_emas = _compute_ema_series(closes, period=fast_period)
        slow_emas = _compute_ema_series(closes, period=slow_period)

        slip = slippage_bps / 10000.0
        tp = take_profit_pct / 100.0
        sl = stop_loss_pct / 100.0

        trade_returns: List[float] = []
        periodic_returns: List[float] = []
        in_position = False
        entry_price = 0.0

        for i in range(start_idx, len(ordered) - 1):
            next_open = float(ordered[i + 1]["open"])
            if next_open <= 0:
                continue

            # Track bar-by-bar portfolio periodic return
            if in_position and i > start_idx and closes[i - 1] > 0:
                periodic_returns.append(round((closes[i] - closes[i - 1]) / closes[i - 1], 6))
            else:
                periodic_returns.append(0.0)

            if not in_position:
                sig = StrategyContract.evaluate_entry(
                    factor_type=fam,
                    closes=closes,
                    highs=highs,
                    lows=lows,
                    idx=i,
                    params=params,
                    fast_ema=fast_emas[i],
                    slow_ema=slow_emas[i],
                    rsi=rsis[i],
                )
                if sig.action == "BUY":
                    entry_price = next_open * (1.0 + slip)
                    in_position = True
            else:
                curr_close = closes[i]
                sig = StrategyContract.evaluate_exit(
                    factor_type=fam,
                    current_price=curr_close,
                    entry_price=entry_price,
                    params=params,
                    fast_ema=fast_emas[i],
                    slow_ema=slow_emas[i],
                    rsi=rsis[i],
                )
                if sig.action == "SELL":
                    exit_price = next_open * (1.0 - slip)
                    net_ret = (exit_price - entry_price) / entry_price
                    trade_returns.append(round(net_ret, 6))
                    in_position = False
                    entry_price = 0.0

        split_idx = int(len(periodic_returns) * 0.6)
        trade_split = int(len(trade_returns) * 0.6)
        return {
            "factor_type": fam,
            "trade_returns": trade_returns,
            "periodic_returns": periodic_returns,
            "in_sample_returns": periodic_returns[:split_idx] if len(periodic_returns) >= 30 else trade_returns[:trade_split],
            "out_of_sample_returns": periodic_returns[split_idx:] if len(periodic_returns) >= 30 else trade_returns[trade_split:],
            "metrics": cls.calculate_metrics(trade_returns, periodic_returns=periodic_returns),
            "information_cutoff_utc": ordered[-1].get("timestamp_utc", ""),
        }

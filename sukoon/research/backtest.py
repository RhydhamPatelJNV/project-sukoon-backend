"""
Project Sukoon — Deterministic Backtest Engine & Performance Metrics (G09, Section 12)
Computes Sharpe, Sortino, Calmar, Max Drawdown, Win Rate, Profit Factor, Expectancy,
and executes chronological, leak-free historical bar backtests with slippage & spread.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import numpy as np

from sukoon.research.strategy_interface import (
    StrategyContract,
    compute_ema_series,
    compute_rsi_series,
    normalize_parameters,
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
    undefined_metrics: Tuple[str, ...] = ()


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


def split_chronological_bars(bars: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Deterministically splits timestamped bars into three non-overlapping chronological windows:
    - train: first 60%
    - validation: next 20%
    - holdout: final 20%
    Rejects unordered or duplicate timestamps.
    """
    if not bars:
        raise ValueError("Cannot split empty bar series.")
    prev_ts: Optional[datetime] = None
    for idx, b in enumerate(bars):
        raw_ts = b.get("timestamp_utc", "")
        if not raw_ts:
            raise ValueError(f"Bar at index {idx} missing timestamp_utc.")
        dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        if prev_ts is not None:
            if dt == prev_ts:
                raise ValueError(f"Duplicate bar timestamp detected: {raw_ts}")
            if dt < prev_ts:
                raise ValueError(f"Unordered bar timestamp detected at index {idx}: {raw_ts} < {prev_ts.isoformat()}")
        prev_ts = dt

    n = len(bars)
    i1 = int(n * 0.60)
    i2 = int(n * 0.80)
    train = bars[:i1]
    val = bars[i1:i2]
    holdout = bars[i2:]

    def _win(seq: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "count": len(seq),
            "start_utc": seq[0].get("timestamp_utc", "") if seq else "",
            "end_utc": seq[-1].get("timestamp_utc", "") if seq else "",
        }

    return {
        "train": train,
        "validation": val,
        "holdout": holdout,
        "windows": {
            "train": _win(train),
            "validation": _win(val),
            "holdout": _win(holdout),
        },
    }


class BacktestEngine:
    """Calculates backtest performance metrics deterministically and executes leak-free backtests."""

    @staticmethod
    def calculate_metrics(
        trade_returns: List[float],
        annualization_factor: float = 252.0,
        periodic_returns: Optional[List[float]] = None,
        risk_free_rate_periodic: float = 0.0,
        mar_periodic: float = 0.0,
        elapsed_years: Optional[float] = None,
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

        # Strict separation: NEVER substitute trade_returns for periodic_returns
        series_src = periodic_returns if (periodic_returns is not None and len(periodic_returns) >= 2) else None
        if not series_src:
            empty_pm = PortfolioPeriodMetrics(
                sample_count=len(periodic_returns or []),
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
                undefined_metrics=("sharpe_ratio", "sortino_ratio", "calmar_ratio", "cagr_pct", "max_drawdown_pct"),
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
        returns = returns[np.isfinite(returns)]
        n_samples = len(returns)
        if n_samples < 2:
            return BacktestEngine.calculate_metrics([], annualization_factor=annualization_factor, periodic_returns=[])

        cum_equity = np.cumprod(1.0 + returns)
        total_return = float(cum_equity[-1] - 1.0)

        # Geometric CAGR over elapsed calendar years (or observed period count / annualization_factor)
        years = float(elapsed_years) if (elapsed_years is not None and elapsed_years > 0) else max(n_samples / annualization_factor, 1.0 / annualization_factor)
        if cum_equity[-1] > 0:
            log_eq = math.log(float(cum_equity[-1]))
            exp_val = min(50.0, max(-50.0, log_eq / max(years, 1e-6)))
            cagr = math.exp(exp_val) - 1.0
        else:
            cagr = -1.0

        running_max = np.maximum.accumulate(cum_equity)
        drawdowns = (cum_equity - running_max) / running_max
        max_dd = float(np.min(drawdowns)) if len(drawdowns) > 0 else 0.0
        abs_max_dd = abs(max_dd)

        excess_ret = returns - risk_free_rate_periodic
        mean_excess = float(np.mean(excess_ret))
        std_ret = float(np.std(excess_ret, ddof=1)) if n_samples > 1 else 0.0
        ann_vol = std_ret * math.sqrt(annualization_factor)
        ann_ret_arith = mean_excess * annualization_factor
        sharpe = (ann_ret_arith / ann_vol) if ann_vol > 1e-9 else 0.0

        # Downside deviation against MAR (Sortino)
        downside_diff = np.minimum(0.0, returns - mar_periodic)
        downside_dev = math.sqrt(float(np.mean(downside_diff ** 2)))
        ann_downside_vol = downside_dev * math.sqrt(annualization_factor)
        sortino = (ann_ret_arith / ann_downside_vol) if ann_downside_vol > 1e-9 else 0.0

        calmar = (cagr / abs_max_dd) if abs_max_dd > 1e-6 else 0.0

        mean_ret = float(np.mean(returns))
        std_raw = float(np.std(returns, ddof=1)) if n_samples > 1 else 0.0
        norm_ret = (returns - mean_ret) / std_raw if std_raw > 1e-9 else np.zeros_like(returns)
        skewness = float(np.mean(norm_ret ** 3))
        kurtosis = float(np.mean(norm_ret ** 4)) if std_raw > 1e-9 else 3.0

        undef: List[str] = []
        if ann_vol <= 1e-9:
            undef.append("sharpe_ratio")
        if ann_downside_vol <= 1e-9:
            undef.append("sortino_ratio")
        if abs_max_dd <= 1e-6:
            undef.append("calmar_ratio")

        evidence_status = "SUFFICIENT_EVIDENCE" if (n_samples >= 20 and (total_trades >= 5 or periodic_returns is not None)) else "INSUFFICIENT_EVIDENCE"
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
            undefined_metrics=tuple(undef),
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
        initial_capital: float = 100000.0,
        position_allocation_pct: float = 0.25,
        commission_per_share: float = 0.005,
        annualization_factor: float = 252.0,
    ) -> Dict[str, Any]:
        """
        Executes a strict chronological, leak-free backtest with marked-to-market portfolio equity curve.
        Signals evaluated at bar[i] close enter/exit at bar[i+1] open with adverse slippage & commission.
        """
        fam = factor_type.upper()
        supported_families = {"MOMENTUM", "MEAN_REVERSION", "VOLATILITY_BREAKOUT", "REGIME_ALPHA"}
        if fam not in supported_families:
            raise ValueError(f"Strategy family '{factor_type}' is not implemented in deterministic backtester.")

        merged_params = dict(parameters or {})
        merged_params.setdefault("fast_period", fast_period)
        merged_params.setdefault("slow_period", slow_period)
        merged_params.setdefault("rsi_period", rsi_period)
        merged_params.setdefault("oversold_threshold", rsi_oversold)
        merged_params.setdefault("take_profit_pct", take_profit_pct)
        merged_params.setdefault("stop_loss_pct", stop_loss_pct)
        params = normalize_parameters(merged_params)

        fast_period = int(params["fast_period"])
        slow_period = int(params["slow_period"])
        rsi_period = int(params["rsi_period"])
        atr_period = int(params["atr_period"])

        start_idx = max(slow_period, rsi_period, atr_period)
        if not bars or len(bars) < start_idx + 5:
            return {
                "factor_type": fam,
                "trade_returns": [],
                "periodic_returns": [],
                "equity_curve": [],
                "in_sample_returns": [],
                "out_of_sample_returns": [],
                "holdout_returns": [],
                "metrics": cls.calculate_metrics([], periodic_returns=[]),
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
        cash = float(initial_capital)
        shares = 0.0
        entry_price = 0.0
        prev_equity = float(initial_capital)

        trade_returns: List[float] = []
        periodic_returns: List[float] = []
        equity_curve: List[Dict[str, Any]] = []

        for i in range(start_idx, len(ordered) - 1):
            next_open = float(ordered[i + 1]["open"])
            next_close = closes[i + 1]
            if next_open <= 0 or next_close <= 0:
                continue

            if shares == 0.0:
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
                    fill_px = next_open * (1.0 + slip)
                    alloc = cash * position_allocation_pct
                    buy_shares = round(alloc / fill_px, 6)
                    if buy_shares > 0:
                        cost = buy_shares * fill_px + (buy_shares * commission_per_share)
                        if cost <= cash:
                            cash -= cost
                            shares = buy_shares
                            entry_price = fill_px
            else:
                sig = StrategyContract.evaluate_exit(
                    factor_type=fam,
                    current_price=closes[i],
                    entry_price=entry_price,
                    params=params,
                    fast_ema=fast_emas[i],
                    slow_ema=slow_emas[i],
                    rsi=rsis[i],
                )
                if sig.action == "SELL":
                    exit_px = next_open * (1.0 - slip)
                    comm = shares * commission_per_share
                    proceeds = (shares * exit_px) - comm
                    net_ret = ((exit_px - entry_price) / entry_price) - ((2.0 * commission_per_share) / entry_price)
                    trade_returns.append(round(net_ret, 6))
                    cash += proceeds
                    shares = 0.0
                    entry_price = 0.0

            # Marked-to-market portfolio equity at end of bar i+1
            curr_equity = cash + (shares * next_close)
            per_ret = ((curr_equity - prev_equity) / prev_equity) if prev_equity > 0 else 0.0
            periodic_returns.append(round(per_ret, 8))
            equity_curve.append({
                "timestamp_utc": ordered[i + 1].get("timestamp_utc", ""),
                "equity": round(curr_equity, 4),
                "cash": round(cash, 4),
                "position_value": round(shares * next_close, 4),
            })
            prev_equity = curr_equity

        n_p = len(periodic_returns)
        split_is = int(n_p * 0.6)
        split_oos = int(n_p * 0.8)
        elapsed_years: Optional[float] = None
        if len(equity_curve) >= 2:
            try:
                t0 = datetime.fromisoformat(equity_curve[0]["timestamp_utc"].replace("Z", "+00:00"))
                t1 = datetime.fromisoformat(equity_curve[-1]["timestamp_utc"].replace("Z", "+00:00"))
                dy = (t1 - t0).total_seconds() / (365.25 * 86400.0)
                if dy > 0:
                    elapsed_years = dy
            except Exception:
                elapsed_years = None
        import hashlib
        import json
        bt_cfg = {
            "factor_type": fam,
            "parameters": params,
            "slippage_bps": slippage_bps,
            "commission_per_share": commission_per_share,
            "position_allocation_pct": position_allocation_pct,
            "initial_capital": initial_capital,
            "annualization_factor": annualization_factor,
            "fill_assumption": "next_bar_open_with_adverse_slippage",
        }
        bt_cfg_hash = hashlib.sha256(json.dumps(bt_cfg, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        return {
            "factor_type": fam,
            "backtest_config": bt_cfg,
            "backtest_config_hash": bt_cfg_hash,
            "trade_returns": trade_returns,
            "periodic_returns": periodic_returns,
            "equity_curve": equity_curve,
            "in_sample_returns": periodic_returns[:split_is],
            "out_of_sample_returns": periodic_returns[split_is:split_oos] if n_p >= 25 else periodic_returns[split_is:],
            "holdout_returns": periodic_returns[split_oos:] if n_p >= 25 else [],
            "metrics": cls.calculate_metrics(
                trade_returns,
                annualization_factor=annualization_factor,
                periodic_returns=periodic_returns,
                elapsed_years=elapsed_years,
            ),
            "information_cutoff_utc": ordered[-1].get("timestamp_utc", ""),
        }

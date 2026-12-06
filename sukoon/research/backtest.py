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

from sukoon.orders.fill_simulator import FILL_MODEL_VERSION, FillSimulator
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType, TimeInForce
from sukoon.research.strategy_interface import (
    StrategyContract,
    annualization_for_timeframe,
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
    profit_factor: Optional[float]
    expectancy: float
    avg_win: float
    avg_loss: float
    profit_factor_status: str = "DEFINED"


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
    invalid_sample_count: int = 0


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
    profit_factor: Optional[float]
    skewness: float
    kurtosis: float
    sortino_ratio: float = 0.0
    calmar_ratio: float = 0.0
    expectancy: float = 0.0
    cagr_pct: float = 0.0
    evidence_status: str = "SUFFICIENT_EVIDENCE"
    profit_factor_status: str = "DEFINED"
    invalid_sample_count: int = 0
    trade_stats: Optional[TradeStatistics] = None
    period_metrics: Optional[PortfolioPeriodMetrics] = None


def _compute_rsi_series(closes: List[float], period: int = 14) -> List[float]:
    return compute_rsi_series(closes, period=period)


def _compute_ema_series(closes: List[float], period: int) -> List[float]:
    return compute_ema_series(closes, period=period)


def validate_bar_series(bars: List[Dict[str, Any]]) -> None:
    """
    Validates bar series: timezone-aware strictly increasing unique UTC timestamps,
    positive finite OHLC prices, high >= max(open, close), low <= min(open, close), non-negative volume.
    Never sorts malformed input into apparent validity.
    """
    if not bars:
        raise ValueError("Bar series is empty.")
    prev_ts: Optional[datetime] = None
    for idx, b in enumerate(bars):
        raw_ts = b.get("timestamp_utc", "")
        if not raw_ts:
            raise ValueError(f"Bar at index {idx} missing timestamp_utc.")
        dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError(f"Timezone-naive timestamp at index {idx}: {raw_ts}")
        if prev_ts is not None:
            if dt == prev_ts:
                raise ValueError(f"Duplicate bar timestamp detected: {raw_ts}")
            if dt < prev_ts:
                raise ValueError(f"Unordered bar timestamp detected at index {idx}: {raw_ts} < {prev_ts.isoformat()}")
        prev_ts = dt
        o, h, l, c = float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"])
        v = float(b.get("volume", 0))
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
            raise ValueError(f"Non-positive or non-finite OHLC at index {idx}")
        if h < max(o, c) or l > min(o, c) or l > h:
            raise ValueError(f"Inconsistent OHLC bounds at index {idx}: O={o} H={h} L={l} C={c}")
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"Invalid volume at index {idx}: {v}")


def split_chronological_bars(bars: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Deterministically splits validated timestamped bars into three non-overlapping chronological windows:
    - train: first 60%, validation: next 20%, holdout: final 20%.
    """
    validate_bar_series(bars)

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
        raw_trades = list(trade_returns or [])
        invalid_trade_count = sum(
            1 for r in raw_trades if (not math.isfinite(float(r))) or float(r) <= -1.0
        )
        if invalid_trade_count > 0:
            empty_ts = TradeStatistics(
                total_trades=len(raw_trades),
                winning_trades=0,
                losing_trades=0,
                win_rate=0.0,
                profit_factor=0.0,
                expectancy=0.0,
                avg_win=0.0,
                avg_loss=0.0,
                profit_factor_status="INVALID_INPUT",
            )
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
                evidence_status="INVALID_INPUT",
                undefined_metrics=("sharpe_ratio", "sortino_ratio", "calmar_ratio", "cagr_pct", "max_drawdown_pct"),
                invalid_sample_count=invalid_trade_count,
            )
            return BacktestMetrics(
                total_trades=len(raw_trades),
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
                cagr_pct=0.0,
                evidence_status="INVALID_INPUT",
                profit_factor_status="INVALID_INPUT",
                invalid_sample_count=invalid_trade_count,
                trade_stats=empty_ts,
                period_metrics=empty_pm,
            )

        t_arr = np.array(raw_trades, dtype=np.float64)
        total_trades = int(len(t_arr))
        winning = int(np.sum(t_arr > 0)) if total_trades > 0 else 0
        losing = int(np.sum(t_arr < 0)) if total_trades > 0 else 0
        win_rate = (winning / total_trades) if total_trades > 0 else 0.0

        gross_profit = float(np.sum(t_arr[t_arr > 0])) if winning > 0 else 0.0
        gross_loss = float(abs(np.sum(t_arr[t_arr < 0]))) if losing > 0 else 0.0
        if losing > 0:
            profit_factor: Optional[float] = round(gross_profit / gross_loss, 4)
            pf_status = "DEFINED"
        elif winning > 0:
            profit_factor = None
            pf_status = "UNDEFINED_NO_LOSSES"
        else:
            profit_factor = 0.0
            pf_status = "NO_TRADES"

        avg_win = (gross_profit / winning) if winning > 0 else 0.0
        avg_loss = (gross_loss / losing) if losing > 0 else 0.0
        expectancy = (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss) if total_trades > 0 else 0.0

        trade_stats = TradeStatistics(
            total_trades=total_trades,
            winning_trades=winning,
            losing_trades=losing,
            win_rate=round(win_rate, 4),
            profit_factor=profit_factor,
            expectancy=round(expectancy, 6),
            avg_win=round(avg_win, 6),
            avg_loss=round(avg_loss, 6),
            profit_factor_status=pf_status,
        )

        # Reject non-finite or <= -100% periodic returns explicitly instead of silently dropping them
        invalid_count = 0
        if periodic_returns is not None:
            invalid_count = sum(1 for r in periodic_returns if (not math.isfinite(float(r))) or float(r) <= -1.0)

        # Strict separation: NEVER substitute trade_returns for periodic_returns
        series_src = periodic_returns if (periodic_returns is not None and len(periodic_returns) >= 2 and invalid_count == 0) else None
        if not series_src:
            status_str = "INVALID_INPUT" if invalid_count > 0 else "INSUFFICIENT_EVIDENCE"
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
                evidence_status=status_str,
                undefined_metrics=("sharpe_ratio", "sortino_ratio", "calmar_ratio", "cagr_pct", "max_drawdown_pct"),
                invalid_sample_count=invalid_count,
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
                profit_factor=profit_factor,
                skewness=0.0,
                kurtosis=3.0,
                sortino_ratio=0.0,
                calmar_ratio=0.0,
                expectancy=round(expectancy, 6),
                cagr_pct=0.0,
                evidence_status=status_str,
                profit_factor_status=pf_status,
                invalid_sample_count=invalid_count,
                trade_stats=trade_stats,
                period_metrics=empty_pm,
            )

        if annualization_factor <= 0:
            raise ValueError(f"annualization_factor must be positive, got {annualization_factor}")
        returns = np.array(series_src, dtype=np.float64)
        if np.any(~np.isfinite(returns)) or np.any(returns <= -1.0):
            raise ValueError("Invalid return value: returns must be finite and > -1.0")
        n_samples = len(returns)

        # Equity path with initial capital equity[0] = 1.0
        equity_path = np.concatenate([np.array([1.0], dtype=np.float64), np.cumprod(1.0 + returns)])
        total_return = float(equity_path[-1] - 1.0)

        # Geometric CAGR over elapsed calendar years (or observed period count / annualization_factor)
        years = float(elapsed_years) if (elapsed_years is not None and elapsed_years > 0) else max(n_samples / annualization_factor, 1.0 / annualization_factor)
        if equity_path[-1] > 0:
            log_eq = math.log(float(equity_path[-1]))
            exp_val = min(50.0, max(-50.0, log_eq / max(years, 1e-6)))
            cagr = math.exp(exp_val) - 1.0
        else:
            cagr = -1.0

        running_max = np.maximum.accumulate(equity_path)
        drawdowns = (equity_path / running_max) - 1.0
        max_dd = float(np.min(drawdowns)) if len(drawdowns) > 0 else 0.0
        abs_max_dd = abs(max_dd)

        excess_ret = returns - risk_free_rate_periodic
        mean_excess = float(np.mean(excess_ret))
        std_ret = float(np.std(excess_ret, ddof=1)) if n_samples > 1 else 0.0
        ann_vol = std_ret * math.sqrt(annualization_factor)
        ann_ret_arith = mean_excess * annualization_factor
        sharpe = (ann_ret_arith / ann_vol) if ann_vol > 1e-9 else 0.0

        # Downside deviation and excess return against MAR (Sortino)
        mar_excess = returns - mar_periodic
        ann_mar_excess = float(np.mean(mar_excess)) * annualization_factor
        downside_diff = np.minimum(0.0, mar_excess)
        downside_dev = math.sqrt(float(np.mean(downside_diff ** 2)))
        ann_downside_vol = downside_dev * math.sqrt(annualization_factor)
        sortino = (ann_mar_excess / ann_downside_vol) if ann_downside_vol > 1e-9 else 0.0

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
            profit_factor=profit_factor,
            skewness=round(skewness, 4),
            kurtosis=round(kurtosis, 4),
            sortino_ratio=round(sortino, 4),
            calmar_ratio=round(calmar, 4),
            expectancy=round(expectancy, 6),
            cagr_pct=round(cagr, 4),
            evidence_status=evidence_status,
            profit_factor_status=pf_status,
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

        fill_sim = FillSimulator(
            base_slippage_bps=slippage_bps,
            commission_per_share=commission_per_share,
            min_commission=0.0,
            fill_ratio=1.0,
        )
        cash = float(initial_capital)
        shares = 0.0
        entry_price = 0.0
        entry_comm = 0.0
        prev_equity = float(initial_capital)

        trade_returns: List[float] = []
        periodic_returns: List[float] = []
        equity_curve: List[Dict[str, Any]] = []

        for i in range(start_idx, len(ordered) - 1):
            next_bar = ordered[i + 1]
            next_open = float(next_bar["open"])
            next_close = closes[i + 1]
            if next_open <= 0 or next_close <= 0:
                continue
            bar_vol = float(next_bar.get("volume", 0.0) or 0.0)
            half_spread = next_open * 0.00025  # 5 bps total spread
            bid_px = max(0.01, next_open - half_spread)
            ask_px = next_open + half_spread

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
                    alloc = cash * position_allocation_pct
                    target_qty = int(alloc // ask_px)
                    if target_qty > 0:
                        ord_buy = Order(
                            order_id=f"bt_buy_{i}",
                            client_order_id=f"bt_buy_{i}",
                            strategy_id="backtest",
                            strategy_version="v1",
                            symbol=str(next_bar.get("symbol", "ASSET")),
                            action=OrderAction.BUY,
                            order_type=OrderType.MARKET,
                            quantity=target_qty,
                            limit_price=None,
                            time_in_force=TimeInForce.DAY,
                            environment="PAPER",
                            created_at_utc=str(next_bar.get("timestamp_utc", "")),
                            current_state=OrderState.SUBMITTED,
                        )
                        fill = fill_sim.simulate_fill(ord_buy, bid_price=bid_px, ask_price=ask_px, bar_volume=bar_vol if bar_vol > 0 else None)
                        if fill is not None and fill.filled_qty > 0:
                            cost = (float(fill.filled_qty) * fill.fill_price) + fill.commission
                            if cost <= cash:
                                cash -= cost
                                shares = float(fill.filled_qty)
                                entry_price = fill.fill_price
                                entry_comm = fill.commission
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
                    ord_sell = Order(
                        order_id=f"bt_sell_{i}",
                        client_order_id=f"bt_sell_{i}",
                        strategy_id="backtest",
                        strategy_version="v1",
                        symbol=str(next_bar.get("symbol", "ASSET")),
                        action=OrderAction.SELL,
                        order_type=OrderType.MARKET,
                        quantity=int(shares) if float(shares).is_integer() else float(shares),
                        limit_price=None,
                        time_in_force=TimeInForce.DAY,
                        environment="PAPER",
                        created_at_utc=str(next_bar.get("timestamp_utc", "")),
                        current_state=OrderState.SUBMITTED,
                    )
                    fill = fill_sim.simulate_fill(ord_sell, bid_price=bid_px, ask_price=ask_px, bar_volume=bar_vol if bar_vol > 0 else None)
                    if fill is not None and fill.filled_qty > 0:
                        sold_qty = float(fill.filled_qty)
                        proceeds = (sold_qty * fill.fill_price) - fill.commission
                        entry_notional = sold_qty * entry_price
                        alloc_entry_comm = entry_comm * (sold_qty / shares) if shares > 0 else 0.0
                        net_pnl = (sold_qty * (fill.fill_price - entry_price)) - alloc_entry_comm - fill.commission
                        net_ret = (net_pnl / entry_notional) if entry_notional > 0 else 0.0
                        trade_returns.append(round(net_ret, 6))
                        cash += proceeds
                        shares = max(0.0, shares - sold_qty)
                        entry_comm = max(0.0, entry_comm - alloc_entry_comm)
                        if shares <= 1e-9:
                            shares = 0.0
                            entry_price = 0.0
                            entry_comm = 0.0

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
            "fill_model_version": FILL_MODEL_VERSION,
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

    @classmethod
    def run_multi_asset_backtest(
        cls,
        bars_by_symbol: Dict[str, List[Dict[str, Any]]],
        universe: List[str],
        timeframe: str = "1Day",
        factor_type: str = "MOMENTUM",
        parameters: Optional[Dict[str, Any]] = None,
        initial_capital: float = 100000.0,
        slippage_bps: float = 2.0,
        commission_per_share: float = 0.005,
        max_position_pct: float = 0.10,
        max_order_notional: float = 10000.0,
        confidence_score: float = 75.0,
    ) -> Dict[str, Any]:
        """
        Deterministic multi-asset portfolio simulator sharing cash, per-symbol positions,
        portfolio-aware sizing (StrategyContract.compute_portfolio_aware_quantity), and FillSimulator.
        Fails closed if any symbol in `universe` is missing.
        """
        ann_factor = annualization_for_timeframe(timeframe)
        if not universe:
            raise ValueError("Universe cannot be empty.")
        missing_syms = [s for s in universe if not bars_by_symbol.get(s)]
        if missing_syms:
            raise ValueError(f"Missing required bar data for universe symbols: {missing_syms}")

        params = normalize_parameters(parameters or {})
        fam = factor_type.upper()
        for sym in universe:
            validate_bar_series(bars_by_symbol[sym])

        # Align on common sorted timestamps across all universe symbols
        common_ts = sorted(set.intersection(*[
            {b["timestamp_utc"] for b in bars_by_symbol[sym]} for sym in universe
        ]))
        by_sym_ts = {
            sym: {b["timestamp_utc"]: b for b in bars_by_symbol[sym]} for sym in universe
        }
        start_idx = max(int(params["slow_period"]), int(params["rsi_period"]), int(params["atr_period"]))
        if len(common_ts) < start_idx + 5:
            return {
                "factor_type": fam,
                "fill_model_version": FILL_MODEL_VERSION,
                "universe": list(universe),
                "timeframe": timeframe,
                "annualization_factor": ann_factor,
                "trade_returns": [],
                "periodic_returns": [],
                "equity_curve": [],
                "metrics": cls.calculate_metrics([], annualization_factor=ann_factor, periodic_returns=[]),
            }

        closes_map = {sym: [float(by_sym_ts[sym][t]["close"]) for t in common_ts] for sym in universe}
        highs_map = {sym: [float(by_sym_ts[sym][t]["high"]) for t in common_ts] for sym in universe}
        lows_map = {sym: [float(by_sym_ts[sym][t]["low"]) for t in common_ts] for sym in universe}
        rsis_map = {sym: _compute_rsi_series(closes_map[sym], period=int(params["rsi_period"])) for sym in universe}
        femas_map = {sym: _compute_ema_series(closes_map[sym], period=int(params["fast_period"])) for sym in universe}
        semas_map = {sym: _compute_ema_series(closes_map[sym], period=int(params["slow_period"])) for sym in universe}

        fill_sim = FillSimulator(base_slippage_bps=slippage_bps, commission_per_share=commission_per_share)
        cash = float(initial_capital)
        positions: Dict[str, float] = {sym: 0.0 for sym in universe}
        avg_cost: Dict[str, float] = {sym: 0.0 for sym in universe}
        entry_fee: Dict[str, float] = {sym: 0.0 for sym in universe}
        prev_equity = float(initial_capital)
        trade_returns: List[float] = []
        periodic_returns: List[float] = []
        equity_curve: List[Dict[str, Any]] = []

        for i in range(start_idx, len(common_ts) - 1):
            t_next = common_ts[i + 1]
            curr_eq = cash + sum(positions[s] * closes_map[s][i] for s in universe)
            for sym in universe:
                next_bar = by_sym_ts[sym][t_next]
                next_open = float(next_bar["open"])
                next_vol = float(next_bar.get("volume", 0.0))
                half_sp = next_open * 0.0005  # 10 bps total spread (5 bps half-spread)
                bid_p = max(0.01, next_open - half_sp)
                ask_p = next_open + half_sp
                if positions[sym] == 0.0:
                    sig = StrategyContract.evaluate_entry(
                        fam, closes_map[sym], highs_map[sym], lows_map[sym], i, params,
                        femas_map[sym][i], semas_map[sym][i], rsis_map[sym][i],
                    )
                    if sig.action == "SELL":
                        raise ValueError(
                            f"SHORT_SELLING_FORBIDDEN_IN_CASH_LONG_POLICY: {sym} emitted SELL entry with 0 position"
                        )
                    if sig.action == "BUY":
                        qty = StrategyContract.compute_portfolio_aware_quantity(
                            confidence_score=confidence_score,
                            price=next_open,
                            available_cash=cash,
                            portfolio_equity=curr_eq,
                            current_symbol_value=0.0,
                            max_position_pct=max_position_pct,
                            max_order_notional=max_order_notional,
                        )
                        if qty > 0 and next_vol > 0:
                            ord_obj = Order.create("bt", "1.0", sym, OrderAction.BUY, qty, OrderType.LIMIT, limit_price=round(next_open * 1.01, 4))
                            ord_obj.transition_to(OrderState.VALIDATED)
                            ord_obj.transition_to(OrderState.GUARDIAN_APPROVED)
                            ord_obj.transition_to(OrderState.SUBMITTED)
                            fr = fill_sim.simulate_fill(ord_obj, bid_p, ask_p, bar_volume=next_vol)
                            if fr:
                                cost = (fr.filled_qty * fr.fill_price) + fr.commission
                                if cost <= cash:
                                    cash -= cost
                                    positions[sym] = float(fr.filled_qty)
                                    avg_cost[sym] = fr.fill_price
                                    entry_fee[sym] = float(fr.commission)
                else:
                    sig = StrategyContract.evaluate_exit(
                        fam, closes_map[sym][i], avg_cost[sym], params,
                        femas_map[sym][i], semas_map[sym][i], rsis_map[sym][i],
                    )
                    if sig.action == "SELL" and next_vol > 0:
                        ord_obj = Order.create("bt", "1.0", sym, OrderAction.SELL, positions[sym], OrderType.LIMIT, limit_price=round(next_open * 0.99, 4))
                        ord_obj.transition_to(OrderState.VALIDATED)
                        ord_obj.transition_to(OrderState.GUARDIAN_APPROVED)
                        ord_obj.transition_to(OrderState.SUBMITTED)
                        fr = fill_sim.simulate_fill(ord_obj, bid_p, ask_p, bar_volume=next_vol)
                        if fr:
                            exited_qty = float(fr.filled_qty)
                            proceeds = (exited_qty * fr.fill_price) - fr.commission
                            cash += proceeds
                            alloc_entry_fee = entry_fee[sym] * (exited_qty / positions[sym]) if positions[sym] > 0 else 0.0
                            entry_notional = exited_qty * avg_cost[sym]
                            net_pnl = exited_qty * (fr.fill_price - avg_cost[sym]) - alloc_entry_fee - float(fr.commission)
                            ret = (net_pnl / entry_notional) if entry_notional > 0 else 0.0
                            trade_returns.append(round(ret, 6))
                            positions[sym] = max(0.0, positions[sym] - exited_qty)
                            entry_fee[sym] = max(0.0, entry_fee[sym] - alloc_entry_fee)
                            if positions[sym] <= 1e-9:
                                positions[sym] = 0.0
                                avg_cost[sym] = 0.0
                                entry_fee[sym] = 0.0

            end_eq = cash + sum(positions[s] * closes_map[s][i + 1] for s in universe)
            per_ret = ((end_eq - prev_equity) / prev_equity) if prev_equity > 0 else 0.0
            periodic_returns.append(round(per_ret, 8))
            equity_curve.append({"timestamp_utc": t_next, "equity": round(end_eq, 4), "cash": round(cash, 4)})
            prev_equity = end_eq

        return {
            "factor_type": fam,
            "fill_model_version": FILL_MODEL_VERSION,
            "universe": list(universe),
            "timeframe": timeframe,
            "annualization_factor": ann_factor,
            "trade_returns": trade_returns,
            "periodic_returns": periodic_returns,
            "equity_curve": equity_curve,
            "metrics": cls.calculate_metrics(trade_returns, annualization_factor=ann_factor, periodic_returns=periodic_returns),
        }

"""
Project Sukoon — Shared Deterministic Strategy Contract
Guarantees differential parity between BacktestEngine and AutonomousTrader live/paper execution.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional


TIMEFRAME_ANNUALIZATION: Dict[str, float] = {
    "1m": 252.0 * 390.0, "1Min": 252.0 * 390.0,
    "2m": 252.0 * 195.0, "2Min": 252.0 * 195.0,
    "5m": 252.0 * 78.0, "5Min": 252.0 * 78.0,
    "10m": 252.0 * 39.0, "10Min": 252.0 * 39.0,
    "15m": 252.0 * 26.0, "15Min": 252.0 * 26.0,
    "30m": 252.0 * 13.0, "30Min": 252.0 * 13.0,
    "1h": 252.0 * 6.5, "1Hour": 252.0 * 6.5,
    "1d": 252.0, "1Day": 252.0,
    "1w": 52.0, "1Week": 52.0,
}


def annualization_for_timeframe(timeframe: str) -> float:
    """Returns exact annualization factor for a supported market-calendar timeframe; rejects unknown frequencies."""
    if timeframe not in TIMEFRAME_ANNUALIZATION:
        raise ValueError(f"Unsupported or irregular timeframe '{timeframe}' for annualization.")
    return TIMEFRAME_ANNUALIZATION[timeframe]


def normalize_parameters(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Normalizes legacy parameter aliases into canonical schema and rejects conflicting aliases.
    """
    raw = dict(params or {})
    if "expansion_multiplier" in raw and "expansion_mult" in raw:
        if float(raw["expansion_multiplier"]) != float(raw["expansion_mult"]):
            raise ValueError(
                f"Conflicting aliases expansion_multiplier={raw['expansion_multiplier']} "
                f"and expansion_mult={raw['expansion_mult']}"
            )
    if "expansion_multiplier" in raw and "expansion_mult" not in raw:
        raw["expansion_mult"] = raw["expansion_multiplier"]
    raw.setdefault("expansion_mult", 1.8)

    if "rsi_threshold" in raw and "oversold_threshold" in raw:
        if float(raw["rsi_threshold"]) != float(raw["oversold_threshold"]):
            raise ValueError(
                f"Conflicting aliases rsi_threshold={raw['rsi_threshold']} "
                f"and oversold_threshold={raw['oversold_threshold']}"
            )
    if "rsi_threshold" in raw and "oversold_threshold" not in raw:
        raw["oversold_threshold"] = raw["rsi_threshold"]
    raw.setdefault("oversold_threshold", 32.0)

    raw.setdefault("fast_period", 9)
    raw.setdefault("slow_period", 21)
    raw.setdefault("rsi_period", 14)
    raw.setdefault("atr_period", 14)
    raw.setdefault("overbought_threshold", 70.0)
    raw.setdefault("rsi_min", 48.0)
    raw.setdefault("rsi_max", 65.0)
    raw.setdefault("take_profit_pct", 2.2)
    raw.setdefault("stop_loss_pct", 1.2)

    if int(raw["fast_period"]) >= int(raw["slow_period"]):
        raise ValueError(f"fast_period ({raw['fast_period']}) must be < slow_period ({raw['slow_period']})")
    if int(raw["rsi_period"]) < 2 or int(raw["atr_period"]) < 2:
        raise ValueError("rsi_period and atr_period must be >= 2")
    return raw


@dataclass(frozen=True)
class StrategySignal:
    action: str  # "BUY", "SELL", or "HOLD"
    reason: str
    rsi: float
    fast_ema: float
    slow_ema: float


def compute_rsi_series(closes: List[float], period: int = 14) -> List[float]:
    """Canonical Wilder's smoothed RSI series (full precision; 100% parity between backtest and live)."""
    rsis = [50.0] * len(closes)
    if period < 2 or len(closes) < period + 1:
        return rsis
    gains = []
    losses = []
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(diff if diff > 0 else 0.0)
        losses.append(abs(diff) if diff < 0 else 0.0)
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period

    def _rsi_from_avgs(ag: float, al: float) -> float:
        if ag == 0.0 and al == 0.0:
            return 50.0
        if al == 0.0:
            return 100.0
        if ag == 0.0:
            return 0.0
        return 100.0 - (100.0 / (1.0 + (ag / al)))

    rsis[period] = _rsi_from_avgs(avg_g, avg_l)
    for idx in range(period + 1, len(closes)):
        diff = closes[idx] - closes[idx - 1]
        g = diff if diff > 0 else 0.0
        l = abs(diff) if diff < 0 else 0.0
        avg_g = ((avg_g * (period - 1)) + g) / period
        avg_l = ((avg_l * (period - 1)) + l) / period
        rsis[idx] = _rsi_from_avgs(avg_g, avg_l)
    return rsis


def compute_atr_series(
    highs: List[float],
    lows: List[float],
    closes: List[float],
    period: int = 14,
) -> List[float]:
    """Canonical True Range & Wilder's smoothed ATR series (0.0 where insufficient history)."""
    n = len(closes)
    atrs = [0.0] * n
    if period < 1 or n == 0 or len(highs) != n or len(lows) != n or n <= period:
        return atrs
    trs = [highs[0] - lows[0]]
    for i in range(1, n):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    atr = sum(trs[1 : period + 1]) / period
    atrs[period] = atr
    for i in range(period + 1, n):
        atr = ((atr * (period - 1)) + trs[i]) / period
        atrs[i] = atr
    return atrs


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
    def evaluate_entry_diagnostics(
        factor_type: str,
        closes: List[float],
        highs: List[float],
        lows: List[float],
        idx: int,
        params: Dict[str, Any],
        fast_ema: float,
        slow_ema: float,
        rsi: float,
    ) -> Tuple[StrategySignal, Dict[str, Any]]:
        fam = (factor_type or "MOMENTUM").upper()
        norm = normalize_parameters(params)
        rsi_oversold = float(norm["oversold_threshold"])
        overbought = float(norm["overbought_threshold"])
        atr_period = int(norm["atr_period"])
        expansion_mult = float(norm["expansion_mult"])
        rsi_min = float(norm["rsi_min"])
        rsi_max = float(norm["rsi_max"])

        buy_signal = False
        reason = "HOLD"
        diag: Dict[str, Any] = {
            "factor_type": fam,
            "inputs": {"fast_ema": fast_ema, "slow_ema": slow_ema, "rsi": rsi, "close": closes[idx] if 0 <= idx < len(closes) else None},
            "thresholds": {},
            "conditions": {},
        }

        if fam == "MOMENTUM":
            ema_ok = fast_ema > slow_ema
            rsi_ok = rsi_min < rsi < rsi_max
            buy_signal = ema_ok and rsi_ok
            diag["thresholds"] = {"rsi_min": rsi_min, "rsi_max": rsi_max}
            diag["conditions"] = {"ema_fast_gt_slow": ema_ok, "rsi_in_bounds": rsi_ok}
            if buy_signal:
                reason = f"Momentum Golden Cross (EMA {fast_ema:.2f} > {slow_ema:.2f}, RSI={rsi:.1f})"
        elif fam == "MEAN_REVERSION":
            oversold_ok = rsi < rsi_oversold
            buy_signal = oversold_ok
            diag["thresholds"] = {"oversold_threshold": rsi_oversold}
            diag["conditions"] = {"rsi_lt_oversold": oversold_ok}
            if buy_signal:
                reason = f"Mean Reversion Oversold (RSI={rsi:.1f} < {rsi_oversold:.1f})"
        elif fam == "VOLATILITY_BREAKOUT":
            if idx >= atr_period + 1 and len(highs) > idx and len(lows) > idx and len(closes) > idx:
                atrs = compute_atr_series(highs[: idx + 1], lows[: idx + 1], closes[: idx + 1], period=atr_period)
                prev_atr = atrs[idx - 1]
                if prev_atr <= 0.0:
                    reason = "INSUFFICIENT_ATR_HISTORY"
                    diag["conditions"] = {"sufficient_atr_history": False}
                else:
                    curr_tr = max(
                        highs[idx] - lows[idx],
                        abs(highs[idx] - closes[idx - 1]),
                        abs(lows[idx] - closes[idx - 1]),
                    )
                    tr_ok = curr_tr > (expansion_mult * prev_atr)
                    high_ok = closes[idx] > highs[idx - 1]
                    buy_signal = tr_ok and high_ok
                    diag["inputs"].update({"curr_tr": curr_tr, "prev_atr": prev_atr, "prev_high": highs[idx - 1]})
                    diag["thresholds"] = {"atr_period": atr_period, "expansion_mult": expansion_mult}
                    diag["conditions"] = {"sufficient_atr_history": True, "tr_expansion_ok": tr_ok, "close_gt_prev_high": high_ok}
                    if buy_signal:
                        reason = f"Volatility Breakout (TR {curr_tr:.2f} > {expansion_mult}x ATR {prev_atr:.2f})"
            else:
                reason = "INSUFFICIENT_ATR_HISTORY"
                diag["conditions"] = {"sufficient_atr_history": False}
        elif fam == "REGIME_ALPHA":
            close_gt_slow = closes[idx] > slow_ema
            ema_ok = fast_ema > slow_ema
            rsi_ok = rsi < overbought
            buy_signal = close_gt_slow and ema_ok and rsi_ok
            diag["thresholds"] = {"overbought_threshold": overbought}
            diag["conditions"] = {"close_gt_slow_ema": close_gt_slow, "ema_fast_gt_slow": ema_ok, "rsi_lt_overbought": rsi_ok}
            if buy_signal:
                reason = f"Regime Alpha Uptrend (Close > Slow EMA {slow_ema:.2f}, RSI={rsi:.1f})"

        sig = StrategySignal(
            action="BUY" if buy_signal else "HOLD",
            reason=reason,
            rsi=rsi,
            fast_ema=fast_ema,
            slow_ema=slow_ema,
        )
        return sig, diag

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
        sig, _ = StrategyContract.evaluate_entry_diagnostics(
            factor_type=factor_type,
            closes=closes,
            highs=highs,
            lows=lows,
            idx=idx,
            params=params,
            fast_ema=fast_ema,
            slow_ema=slow_ema,
            rsi=rsi,
        )
        return sig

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

    @staticmethod
    def compute_target_quantity(
        confidence_score: float,
        price: float,
        base_notional: float = 3500.0,
        allow_fractional: bool = False,
    ) -> Any:
        if price <= 0:
            return 0
        confidence_ratio = max(0.3, min(1.0, float(confidence_score) / 100.0))
        target_notional = base_notional * confidence_ratio
        if allow_fractional:
            from decimal import Decimal, ROUND_DOWN
            step = Decimal("0.000001")
            cap_dec = Decimal(str(target_notional))
            px_dec = Decimal(str(price))
            qty_dec = (cap_dec / px_dec).quantize(step, rounding=ROUND_DOWN)
            while qty_dec > Decimal("0") and (qty_dec * px_dec) > cap_dec:
                qty_dec = max(Decimal("0"), qty_dec - step)
            return float(qty_dec)
        return int(target_notional // price)

    @staticmethod
    def compute_portfolio_aware_quantity_with_diagnostics(
        confidence_score: float,
        price: float,
        available_cash: float,
        portfolio_equity: float,
        current_symbol_value: float = 0.0,
        max_position_pct: float = 0.10,
        max_order_notional: float = 10000.0,
        risk_budget_notional: float = 3500.0,
        allow_fractional: bool = False,
        fee_buffer_pct: float = 0.002,
    ) -> Tuple[Any, Dict[str, Any]]:
        """
        Deterministic portfolio-aware sizing shared by backtest and paper execution,
        returning (quantity, diagnostics) so zero-quantity outcomes are observable.
        """
        import math
        share_mode = "FRACTIONAL" if allow_fractional else "WHOLE_SHARES"
        min_qty = 0.0001 if allow_fractional else 1
        if not math.isfinite(price) or price <= 0 or portfolio_equity <= 0 or available_cash <= 0:
            return 0, {
                "reason_code": "SIZE_ROUNDED_TO_ZERO",
                "share_mode": share_mode,
                "min_quantity_needed": min_qty,
                "price": price,
                "notional_cap": 0.0,
                "strategy_budget": 0.0,
                "cash_budget": 0.0,
                "symbol_room": 0.0,
                "max_order_notional": max_order_notional,
                "quantity": 0,
            }
        conf = max(0.3, min(1.0, float(confidence_score) / 100.0))
        strategy_budget = risk_budget_notional * conf
        cash_budget = available_cash / (1.0 + max(0.0, fee_buffer_pct))
        symbol_room = max(0.0, (portfolio_equity * max_position_pct) - max(0.0, current_symbol_value))
        notional_cap = min(strategy_budget, cash_budget, symbol_room, max_order_notional)
        if notional_cap <= 0:
            qty = 0
        elif allow_fractional:
            from decimal import Decimal, ROUND_DOWN
            step = Decimal("0.000001")
            cap_dec = Decimal(str(notional_cap))
            px_dec = Decimal(str(price))
            qty_dec = (cap_dec / px_dec).quantize(step, rounding=ROUND_DOWN)
            while qty_dec > Decimal("0") and (qty_dec * px_dec) > cap_dec:
                qty_dec = max(Decimal("0"), qty_dec - step)
            qty = float(qty_dec) if qty_dec >= Decimal("0.0001") else 0
        else:
            qty = int(notional_cap // price)
            while qty > 0 and (qty * price) > notional_cap:
                qty -= 1
        diag: Dict[str, Any] = {
            "share_mode": share_mode,
            "min_quantity_needed": min_qty,
            "price": price,
            "strategy_budget": round(strategy_budget, 4),
            "cash_budget": round(cash_budget, 4),
            "symbol_room": round(symbol_room, 4),
            "max_order_notional": max_order_notional,
            "notional_cap": round(notional_cap, 4),
            "quantity": qty,
        }
        if qty <= 0:
            diag["reason_code"] = "SIZE_ROUNDED_TO_ZERO"
        return qty, diag

    @staticmethod
    def compute_portfolio_aware_quantity(
        confidence_score: float,
        price: float,
        available_cash: float,
        portfolio_equity: float,
        current_symbol_value: float = 0.0,
        max_position_pct: float = 0.10,
        max_order_notional: float = 10000.0,
        risk_budget_notional: float = 3500.0,
        allow_fractional: bool = False,
        fee_buffer_pct: float = 0.002,
    ) -> Any:
        qty, _ = StrategyContract.compute_portfolio_aware_quantity_with_diagnostics(
            confidence_score=confidence_score,
            price=price,
            available_cash=available_cash,
            portfolio_equity=portfolio_equity,
            current_symbol_value=current_symbol_value,
            max_position_pct=max_position_pct,
            max_order_notional=max_order_notional,
            risk_budget_notional=risk_budget_notional,
            allow_fractional=allow_fractional,
            fee_buffer_pct=fee_buffer_pct,
        )
        return qty

"""
Project Sukoon — Timeframe-Aware Historical Market Data Pipeline (Section 4.1 & 4.2)
Retrieves and aggregates genuine OHLCV candles across supported US equity timeframes,
excludes incomplete forming candles, deduplicates timestamps, caches with TTL,
and validates every bar through DataQualityEngine.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sukoon.core.clock import USMarketCalendar
from sukoon.data.quality import DataQualityEngine, DataQualityStatus

TIMEFRAME_SECONDS: Dict[str, int] = {
    "1m": 60, "1Min": 60,
    "2m": 120, "2Min": 120,
    "5m": 300, "5Min": 300,
    "10m": 600, "10Min": 600,
    "15m": 900, "15Min": 900,
    "30m": 1800, "30Min": 1800,
    "1h": 3600, "1Hour": 3600,
    "2h": 7200, "2Hour": 7200,
    "4h": 14400, "4Hour": 14400,
    "1d": 86400, "1Day": 86400,
    "1w": 604800, "1Week": 604800,
    "1M": 2592000, "1Month": 2592000,
}

# Maps requested timeframe -> (native Alpaca timeframe, aggregation factor)
ALPACA_TF_MAP: Dict[str, Tuple[str, int]] = {
    "1m": ("1Min", 1), "1Min": ("1Min", 1),
    "2m": ("1Min", 2), "2Min": ("1Min", 2),
    "5m": ("5Min", 1), "5Min": ("5Min", 1),
    "10m": ("5Min", 2), "10Min": ("5Min", 2),
    "15m": ("15Min", 1), "15Min": ("15Min", 1),
    "30m": ("30Min", 1), "30Min": ("30Min", 1),
    "1h": ("1Hour", 1), "1Hour": ("1Hour", 1),
    "2h": ("1Hour", 2), "2Hour": ("1Hour", 2),
    "4h": ("1Hour", 4), "4Hour": ("1Hour", 4),
    "1d": ("1Day", 1), "1Day": ("1Day", 1),
    "1w": ("1Week", 1), "1Week": ("1Week", 1),
    "1M": ("1Month", 1), "1Month": ("1Month", 1),
}


def parse_bar_timestamp(ts_str: str) -> Optional[datetime]:
    if not ts_str:
        return None
    try:
        clean = ts_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _classify_session(dt_et: datetime) -> Tuple[str, datetime, datetime]:
    """Classifies US equity session in America/New_York using exchange holiday & early-close calendar."""
    d = dt_et.date()
    tz = dt_et.tzinfo
    bounds = USMarketCalendar.get_session_bounds_et(d)
    if bounds is None:
        return "CLOSED", datetime.combine(d, dt_time(0, 0), tzinfo=tz), datetime.combine(d, dt_time(0, 0), tzinfo=tz)

    rth_open_t, rth_close_t = bounds
    t = dt_et.time()
    if rth_open_t <= t < rth_close_t:
        return "REGULAR_MARKET", datetime.combine(d, rth_open_t, tzinfo=tz), datetime.combine(d, rth_close_t, tzinfo=tz)
    if dt_time(4, 0) <= t < rth_open_t:
        return "PRE_MARKET", datetime.combine(d, dt_time(4, 0), tzinfo=tz), datetime.combine(d, rth_open_t, tzinfo=tz)
    if rth_close_t <= t < dt_time(20, 0):
        return "AFTER_HOURS", datetime.combine(d, rth_close_t, tzinfo=tz), datetime.combine(d, dt_time(20, 0), tzinfo=tz)
    return "CLOSED", datetime.combine(d, dt_time(0, 0), tzinfo=tz), datetime.combine(d, dt_time(0, 0), tzinfo=tz)


def aggregate_bars(bars: List[Dict[str, Any]], factor: int, target_tf: str) -> List[Dict[str, Any]]:
    """
    Aggregates completed lower-timeframe bars into exact US-exchange-session-aligned
    higher-timeframe OHLCV candles, respecting holidays, early closes, shortened closing buckets,
    and exact expected constituent timestamps (Section 16).
    """
    if factor <= 1 or not bars:
        return bars

    tf_secs = TIMEFRAME_SECONDS.get(target_tf, 60)
    src_secs = max(1, tf_secs // factor)
    buckets: Dict[Tuple[str, int, int], List[Tuple[int, Dict[str, Any]]]] = {}

    for b in bars:
        dt_utc = parse_bar_timestamp(b.get("timestamp_utc", ""))
        if not dt_utc:
            continue
        et_tz = USMarketCalendar.get_eastern_tz(dt_utc)
        dt_et = dt_utc.astimezone(et_tz)
        session_type, anchor_et, session_end_et = _classify_session(dt_et)
        if session_type == "CLOSED":
            continue

        elapsed_secs = max(0, int((dt_et - anchor_et).total_seconds()))
        bucket_idx = elapsed_secs // tf_secs
        bucket_start_et = anchor_et + timedelta(seconds=bucket_idx * tf_secs)
        bucket_end_et = min(bucket_start_et + timedelta(seconds=tf_secs), session_end_et)
        bucket_start_epoch = int(bucket_start_et.astimezone(timezone.utc).timestamp())
        bucket_end_epoch = int(bucket_end_et.astimezone(timezone.utc).timestamp())
        bar_epoch = int(dt_utc.timestamp())
        buckets.setdefault((session_type, bucket_start_epoch, bucket_end_epoch), []).append((bar_epoch, b))

    aggregated: List[Dict[str, Any]] = []
    for (session_type, bucket_epoch, bucket_end_epoch) in sorted(buckets.keys(), key=lambda k: k[1]):
        items = sorted(buckets[(session_type, bucket_epoch, bucket_end_epoch)], key=lambda x: x[0])
        unique_epochs = {ep for ep, _ in items}
        expected_secs = max(src_secs, bucket_end_epoch - bucket_epoch)
        expected_count = max(1, expected_secs // src_secs)
        expected_epochs = {bucket_epoch + (k * src_secs) for k in range(expected_count)}
        is_complete = expected_epochs.issubset(unique_epochs)
        if not is_complete:
            # Exclude incomplete buckets with missing constituent intervals
            continue
        group = [b for _, b in items]
        start_iso = datetime.fromtimestamp(bucket_epoch, tz=timezone.utc).isoformat()
        end_iso = datetime.fromtimestamp(bucket_end_epoch, tz=timezone.utc).isoformat()
        aggregated.append({
            "open": group[0]["open"],
            "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group),
            "close": group[-1]["close"],
            "volume": sum(x["volume"] for x in group),
            "timestamp_utc": start_iso,
            "start_timestamp_utc": start_iso,
            "end_timestamp_utc": end_iso,
            "timeframe": target_tf,
            "session_type": session_type,
            "constituent_count": len(unique_epochs),
            "expected_constituent_count": expected_count,
            "is_complete": is_complete,
            "provider": group[0].get("provider", "alpaca"),
            "feed": group[0].get("feed", "iex"),
            "adjustment": group[0].get("adjustment", "split"),
            "completed": True,
        })
    return aggregated


class TimeframeBarPipeline:
    """
    Timeframe-aware historical candle manager with TTL caching, deduplication,
    incomplete-candle exclusion, and DataQualityEngine validation.
    """

    def __init__(self, quality_engine: Optional[DataQualityEngine] = None) -> None:
        self.quality_engine = quality_engine or DataQualityEngine()
        # Cache key: (symbol, timeframe, days, feed, adjustment, session) -> (cached_at_epoch, bars)
        self._cache: Dict[Tuple[str, str, int, str, str, str], Tuple[float, List[Dict[str, Any]]]] = {}
        self._max_cache_entries = 128

    def get_completed_bars(
        self,
        broker: Any,
        symbol: str,
        timeframe: str = "1Day",
        days: int = 90,
        now_utc: Optional[datetime] = None,
        force_refresh: bool = False,
        expected_feed: Optional[str] = None,
        adjustment: str = "split",
        session: str = "regular",
        require_full_coverage: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Returns validated, chronologically ordered, completed OHLCV candles for the requested timeframe.
        Never includes currently forming incomplete candles. Returns fresh copies from cache.
        """
        sym = symbol.upper()
        if timeframe not in ALPACA_TF_MAP:
            raise ValueError(f"Unsupported timeframe '{timeframe}'. Supported: {list(ALPACA_TF_MAP.keys())}")

        feed = (expected_feed or getattr(broker, "data_feed", None) or "iex").lower()
        tf_secs = TIMEFRAME_SECONDS[timeframe]
        ttl = 55.0 if tf_secs < 3600 else (300.0 if tf_secs < 86400 else 1800.0)
        cache_key = (sym, timeframe, int(days), feed, adjustment, session)
        now_epoch = time.time()

        if not force_refresh:
            cached = self._cache.get(cache_key)
            if cached and (now_epoch - cached[0]) < ttl:
                return [dict(b) for b in cached[1]]

        if not broker or not getattr(broker, "is_configured", False):
            return []

        native_tf, factor = ALPACA_TF_MAP[timeframe]
        t0 = time.time()
        if hasattr(broker, "fetch_bars_checked"):
            res = broker.fetch_bars_checked(symbol=sym, days=days, timeframe=native_tf, limit=1000)
            res_data = res.data if isinstance(res.data, dict) else {}
            has_complete_flag = res_data.get("complete") is True
            has_valid_pages = isinstance(res_data.get("page_count"), int) and res_data.get("page_count", 0) >= 1
            if not res.success or not has_complete_flag or not has_valid_pages or res_data.get("next_page_token") is not None:
                raise RuntimeError(
                    f"Incomplete or failed bar fetch for {sym}: "
                    f"success={res.success} complete={res_data.get('complete')} "
                    f"page_count={res_data.get('page_count')} err={res.error_code} {res.error_message}"
                )
            raw_bars = res_data.get("bars", [])
        else:
            if require_full_coverage:
                raise RuntimeError(f"Broker adapter for {sym} lacks fetch_bars_checked completeness metadata")
            raw_bars = broker.get_latest_bars(sym, days=days, timeframe=native_tf, limit=1000)
        self.quality_engine.record_latency((time.time() - t0) * 1000.0)

        ref_now = now_utc or datetime.now(timezone.utc)
        native_secs = TIMEFRAME_SECONDS[native_tf]

        # Deduplicate, sort chronologically, validate OHLC, and exclude incomplete forming candles
        seen_ts: set[str] = set()
        clean_native: List[Dict[str, Any]] = []
        for b in sorted(raw_bars, key=lambda x: x.get("timestamp_utc", "")):
            ts_str = b.get("timestamp_utc", "")
            if not ts_str or ts_str in seen_ts:
                continue
            dt = parse_bar_timestamp(ts_str)
            if not dt:
                continue
            # Exclude currently forming candle (bar_end > ref_now)
            if dt + timedelta(seconds=native_secs) > ref_now:
                continue

            status, _ = self.quality_engine.validate_bar(
                open_p=b["open"],
                high_p=b["high"],
                low_p=b["low"],
                close_p=b["close"],
                volume=b["volume"],
            )
            if status != DataQualityStatus.VALIDATED:
                continue

            seen_ts.add(ts_str)
            b["completed"] = True
            clean_native.append(b)

        result = aggregate_bars(clean_native, factor, timeframe) if factor > 1 else clean_native

        if require_full_coverage and days >= 30:
            if len(result) < 2:
                raise RuntimeError(f"Insufficient history for {sym}: only {len(result)} bars returned for {days}d window")
            from zoneinfo import ZoneInfo
            try:
                ny_tz: Any = ZoneInfo("America/New_York")
            except Exception:
                ny_tz = timezone(timedelta(hours=-5))
            win_start_ny = (ref_now - timedelta(days=days)).astimezone(ny_tz).date()
            win_end_ny = ref_now.astimezone(ny_tz).date()

            # Observed NYSE session dates in result
            bar_dts = [parse_bar_timestamp(b["timestamp_utc"]) for b in result]
            bar_dts = [d for d in bar_dts if d is not None]
            if len(bar_dts) < 2:
                raise RuntimeError(f"Insufficient parseable timestamps for {sym}")
            observed_sessions = {d.astimezone(ny_tz).date() for d in bar_dts}

            # Expected US weekday sessions (Mon-Fri, accounting for ~9 annual US market holidays via 95% threshold)
            expected_sessions = []
            cur_d = win_start_ny
            while cur_d <= win_end_ny:
                if cur_d.weekday() < 5:
                    expected_sessions.append(cur_d)
                cur_d += timedelta(days=1)

            if expected_sessions:
                coverage_ratio = len(observed_sessions) / len(expected_sessions)
                if coverage_ratio < 0.90:
                    raise RuntimeError(
                        f"Incomplete history coverage (INSUFFICIENT_MARKET_DATA_COVERAGE) for {sym} ({timeframe}): "
                        f"observed {len(observed_sessions)}/{len(expected_sessions)} sessions ({coverage_ratio:.1%})"
                    )

            first_dt = bar_dts[0]
            last_dt = bar_dts[-1]
            start_lag_days = (first_dt.astimezone(ny_tz).date() - win_start_ny).days
            end_lag_days = (win_end_ny - last_dt.astimezone(ny_tz).date()).days
            if start_lag_days > 5 or end_lag_days > 5:
                raise RuntimeError(
                    f"Incomplete boundary coverage for {sym} ({timeframe}): "
                    f"start_lag={start_lag_days}d end_lag={end_lag_days}d"
                )

            if tf_secs < 86400:
                for idx in range(1, len(bar_dts)):
                    prev_ny = bar_dts[idx - 1].astimezone(ny_tz)
                    curr_ny = bar_dts[idx].astimezone(ny_tz)
                    if prev_ny.date() == curr_ny.date():
                        gap_s = (curr_ny - prev_ny).total_seconds()
                        if gap_s > (tf_secs * 2.5):
                            raise RuntimeError(
                                f"INTRADAY_GAP_DETECTED for {sym} ({timeframe}) on {curr_ny.date()}: "
                                f"gap={gap_s:.0f}s > {tf_secs * 2.5:.0f}s"
                            )

        if len(self._cache) >= self._max_cache_entries:
            oldest_key = min(self._cache.keys(), key=lambda k: self._cache[k][0])
            self._cache.pop(oldest_key, None)
        self._cache[cache_key] = (now_epoch, [dict(b) for b in result])
        return [dict(b) for b in result]

    @staticmethod
    def validate_bar_completeness(
        bars: List[Dict[str, Any]],
        timeframe: str,
        expected_feed: str = "iex",
        now_utc: Optional[datetime] = None,
        max_staleness_seconds: Optional[float] = None,
    ) -> Tuple[bool, List[str]]:
        """
        Validates bar series for monotonic timestamps, duplicates, feed identity,
        future-bar leakage, and optional staleness. Fails closed on any violation.
        """
        reasons: List[str] = []
        if not bars:
            return False, ["NO_BARS_AVAILABLE"]
        ref_now = now_utc or datetime.now(timezone.utc)
        prev_dt: Optional[datetime] = None
        seen: set[str] = set()
        for b in bars:
            ts_str = b.get("timestamp_utc", "")
            if ts_str in seen:
                reasons.append(f"DUPLICATE_TIMESTAMP:{ts_str}")
                break
            seen.add(ts_str)
            dt = parse_bar_timestamp(ts_str)
            if dt is None:
                reasons.append(f"INVALID_TIMESTAMP:{ts_str}")
                break
            if dt > ref_now:
                reasons.append(f"FUTURE_BAR_DETECTED:{ts_str}")
                break
            if prev_dt is not None and dt <= prev_dt:
                reasons.append(f"NON_MONOTONIC_TIMESTAMP:{ts_str}")
                break
            prev_dt = dt
            feed = b.get("feed")
            if expected_feed and feed and feed != expected_feed:
                reasons.append(f"UNEXPECTED_FEED:{feed}!= {expected_feed}")
                break
        if not reasons and max_staleness_seconds is not None and prev_dt is not None:
            age = (ref_now - prev_dt).total_seconds()
            if age > max_staleness_seconds:
                reasons.append(f"STALE_BAR_SERIES:{age:.1f}s>{max_staleness_seconds}s")
        return len(reasons) == 0, reasons


SUPPORTED_MISSING_BAR_POLICIES = frozenset({
    "US_EXCHANGE_CALENDAR_AWARE",
    "STRICT_CONTIGUOUS",
    "ALLOW_KNOWN_GAPS_WITH_RECORD",
})

SUPPORTED_ADJUSTMENT_BASES = frozenset({"split", "raw", "all", "dividend_split"})


@dataclass(frozen=True)
class MarketBar:
    """Canonical immutable market-data bar contract."""
    symbol: str
    timeframe: str
    timestamp_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    source_feed: str
    adjustment_basis: str
    retrieved_at_utc: datetime
    completed: bool = True

    def __post_init__(self) -> None:
        if not self.symbol or not isinstance(self.symbol, str):
            raise ValueError("MarketBar symbol must be a non-empty string")
        if self.timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe: {self.timeframe}")
        if not isinstance(self.timestamp_utc, datetime) or self.timestamp_utc.tzinfo is None:
            raise ValueError("MarketBar timestamp_utc must be a UTC-aware datetime")
        if not isinstance(self.retrieved_at_utc, datetime) or self.retrieved_at_utc.tzinfo is None:
            raise ValueError("MarketBar retrieved_at_utc must be a UTC-aware datetime")
        if not self.source_feed or not isinstance(self.source_feed, str):
            raise ValueError("MarketBar source_feed must be a non-empty string")
        if self.adjustment_basis not in SUPPORTED_ADJUSTMENT_BASES:
            raise ValueError(f"Unsupported adjustment_basis: {self.adjustment_basis}")

        for fname in ("open", "high", "low", "close"):
            val = getattr(self, fname)
            if not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
                raise ValueError(f"MarketBar {fname} must be finite and positive, got {val}")
        if not isinstance(self.volume, (int, float)) or not math.isfinite(self.volume) or self.volume < 0:
            raise ValueError(f"MarketBar volume must be finite and nonnegative, got {self.volume}")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close) or self.low > self.high:
            raise ValueError(
                f"MarketBar OHLC bounds inconsistent for {self.symbol}@{self.timestamp_utc.isoformat()}: "
                f"O={self.open} H={self.high} L={self.low} C={self.close}"
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "timestamp_utc": self.timestamp_utc.astimezone(timezone.utc).isoformat(),
            "open": float(self.open),
            "high": float(self.high),
            "low": float(self.low),
            "close": float(self.close),
            "volume": float(self.volume),
            "source_feed": self.source_feed,
            "adjustment_basis": self.adjustment_basis,
            "retrieved_at_utc": self.retrieved_at_utc.astimezone(timezone.utc).isoformat(),
            "completed": bool(self.completed),
        }


@dataclass(frozen=True)
class MarketDataSnapshot:
    """
    Canonical immutable, hash-pinned market-data snapshot used across API qualification,
    research, backtests, paper execution, and recovery.
    """
    symbol: str
    timeframe: str
    bars: Tuple[MarketBar, ...]
    source_feed: str
    adjustment_basis: str
    retrieved_at_utc: datetime
    missing_bar_policy: str = "US_EXCHANGE_CALENDAR_AWARE"
    data_hash: str = ""
    gap_report: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.bars:
            raise ValueError("MarketDataSnapshot requires at least one bar")
        if self.timeframe not in TIMEFRAME_SECONDS:
            raise ValueError(f"Unsupported timeframe: {self.timeframe}")
        if self.missing_bar_policy not in SUPPORTED_MISSING_BAR_POLICIES:
            raise ValueError(f"Unsupported missing_bar_policy: {self.missing_bar_policy}")
        if self.adjustment_basis not in SUPPORTED_ADJUSTMENT_BASES:
            raise ValueError(f"Unsupported adjustment_basis: {self.adjustment_basis}")
        if not isinstance(self.retrieved_at_utc, datetime) or self.retrieved_at_utc.tzinfo is None:
            raise ValueError("retrieved_at_utc must be UTC-aware")

        prev_ts: Optional[datetime] = None
        detected_gaps: List[str] = list(self.gap_report)
        tf_secs = TIMEFRAME_SECONDS[self.timeframe]

        for bar in self.bars:
            if bar.symbol != self.symbol:
                raise ValueError(f"Snapshot symbol mismatch: {bar.symbol} != {self.symbol}")
            if bar.timeframe != self.timeframe:
                raise ValueError(f"Snapshot timeframe mismatch: {bar.timeframe} != {self.timeframe}")
            if bar.source_feed != self.source_feed:
                raise ValueError(f"Snapshot source_feed mismatch: {bar.source_feed} != {self.source_feed}")
            if bar.adjustment_basis != self.adjustment_basis:
                raise ValueError(f"Snapshot adjustment_basis mismatch: {bar.adjustment_basis} != {self.adjustment_basis}")
            if prev_ts is not None:
                if bar.timestamp_utc <= prev_ts:
                    raise ValueError(
                        f"Snapshot timestamps must be strictly increasing: "
                        f"{bar.timestamp_utc.isoformat()} <= {prev_ts.isoformat()}"
                    )
                delta_s = (bar.timestamp_utc - prev_ts).total_seconds()
                if delta_s > tf_secs * 1.5:
                    if self.missing_bar_policy == "STRICT_CONTIGUOUS":
                        raise ValueError(
                            f"STRICT_CONTIGUOUS gap detected in {self.symbol}@{self.timeframe}: "
                            f"{prev_ts.isoformat()} -> {bar.timestamp_utc.isoformat()} ({delta_s:.0f}s)"
                        )
                    # Record whether gap crosses non-trading / holiday / session boundary
                    et_tz = USMarketCalendar.get_eastern_tz(bar.timestamp_utc)
                    prev_et = prev_ts.astimezone(et_tz)
                    curr_et = bar.timestamp_utc.astimezone(et_tz)
                    if prev_et.date() == curr_et.date():
                        bounds = USMarketCalendar.get_session_bounds_et(curr_et.date())
                        if bounds is not None and bounds[0] <= prev_et.time() < bounds[1] and bounds[0] <= curr_et.time() < bounds[1]:
                            detected_gaps.append(
                                f"INTRASESSION_GAP:{prev_ts.isoformat()}->{bar.timestamp_utc.isoformat()}"
                            )
            prev_ts = bar.timestamp_utc

        object.__setattr__(self, "gap_report", tuple(detected_gaps))
        if not self.data_hash:
            canonical = json.dumps(
                {
                    "symbol": self.symbol,
                    "timeframe": self.timeframe,
                    "source_feed": self.source_feed,
                    "adjustment_basis": self.adjustment_basis,
                    "missing_bar_policy": self.missing_bar_policy,
                    "bars": [b.to_dict() for b in self.bars],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            object.__setattr__(self, "data_hash", hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    @classmethod
    def from_raw_bars(
        cls,
        symbol: str,
        timeframe: str,
        raw_bars: List[Dict[str, Any]],
        source_feed: str = "iex",
        adjustment_basis: str = "split",
        retrieved_at_utc: Optional[datetime] = None,
        missing_bar_policy: str = "US_EXCHANGE_CALENDAR_AWARE",
        now_utc: Optional[datetime] = None,
    ) -> "MarketDataSnapshot":
        if not raw_bars:
            raise ValueError(f"Cannot build MarketDataSnapshot for {symbol}@{timeframe}: empty bars")
        ret_utc = (retrieved_at_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ref_now = (now_utc or ret_utc).astimezone(timezone.utc)
        tf_secs = TIMEFRAME_SECONDS.get(timeframe)
        if tf_secs is None:
            raise ValueError(f"Unsupported timeframe: {timeframe}")

        market_bars: List[MarketBar] = []
        for idx, b in enumerate(raw_bars):
            raw_ts = b.get("timestamp_utc") or b.get("timestamp") or b.get("t")
            dt = parse_bar_timestamp(str(raw_ts)) if raw_ts is not None else None
            if dt is None:
                raise ValueError(f"Invalid or missing timestamp_utc at bar index {idx} for {symbol}")
            if dt > ref_now:
                raise ValueError(f"Future bar detected at {dt.isoformat()} > {ref_now.isoformat()}")
            bar_feed = str(b.get("feed") or b.get("source_feed") or source_feed)
            bar_adj = str(b.get("adjustment_basis") or b.get("adjustment") or adjustment_basis)
            bar_ret = b.get("retrieved_at_utc")
            if isinstance(bar_ret, str):
                parsed_ret = parse_bar_timestamp(bar_ret) or ret_utc
            elif isinstance(bar_ret, datetime) and bar_ret.tzinfo is not None:
                parsed_ret = bar_ret.astimezone(timezone.utc)
            else:
                parsed_ret = ret_utc

            market_bars.append(
                MarketBar(
                    symbol=symbol.upper(),
                    timeframe=timeframe,
                    timestamp_utc=dt,
                    open=float(b["open"]),
                    high=float(b["high"]),
                    low=float(b["low"]),
                    close=float(b["close"]),
                    volume=float(b["volume"]),
                    source_feed=bar_feed,
                    adjustment_basis=bar_adj,
                    retrieved_at_utc=parsed_ret,
                    completed=bool(b.get("completed", True)),
                )
            )
        return cls(
            symbol=symbol.upper(),
            timeframe=timeframe,
            bars=tuple(market_bars),
            source_feed=source_feed,
            adjustment_basis=adjustment_basis,
            retrieved_at_utc=ret_utc,
            missing_bar_policy=missing_bar_policy,
        )

    def to_bar_dicts(self) -> List[Dict[str, Any]]:
        return [b.to_dict() for b in self.bars]


def align_snapshots_by_timestamp(
    snapshots: Dict[str, MarketDataSnapshot],
) -> Tuple[List[datetime], Dict[str, Dict[datetime, MarketBar]]]:
    """
    Strictly aligns multiple MarketDataSnapshot objects on their shared UTC timestamps.
    Never shifts indices or forward-fills missing timestamps silently.
    """
    if not snapshots:
        return [], {}
    by_sym: Dict[str, Dict[datetime, MarketBar]] = {}
    common_ts: Optional[set[datetime]] = None
    for sym, snap in snapshots.items():
        ts_map = {b.timestamp_utc: b for b in snap.bars}
        by_sym[sym] = ts_map
        if common_ts is None:
            common_ts = set(ts_map.keys())
        else:
            common_ts &= set(ts_map.keys())
    sorted_ts = sorted(common_ts or [])
    return sorted_ts, by_sym

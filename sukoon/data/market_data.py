"""
Project Sukoon — Timeframe-Aware Historical Market Data Pipeline (Section 4.1 & 4.2)
Retrieves and aggregates genuine OHLCV candles across supported US equity timeframes,
excludes incomplete forming candles, deduplicates timestamps, caches with TTL,
and validates every bar through DataQualityEngine.
"""
from __future__ import annotations

import time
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
        # Cache key: (symbol, timeframe) -> (cached_at_epoch, bars)
        self._cache: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
        self._max_cache_entries = 128

    def get_completed_bars(
        self,
        broker: Any,
        symbol: str,
        timeframe: str = "1Day",
        days: int = 90,
        now_utc: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns validated, chronologically ordered, completed OHLCV candles for the requested timeframe.
        Never includes currently forming incomplete candles.
        """
        sym = symbol.upper()
        if timeframe not in ALPACA_TF_MAP:
            raise ValueError(f"Unsupported timeframe '{timeframe}'. Supported: {list(ALPACA_TF_MAP.keys())}")

        tf_secs = TIMEFRAME_SECONDS[timeframe]
        ttl = 55.0 if tf_secs < 3600 else (300.0 if tf_secs < 86400 else 1800.0)
        cache_key = (sym, timeframe)
        now_epoch = time.time()

        cached = self._cache.get(cache_key)
        if cached and (now_epoch - cached[0]) < ttl:
            return cached[1]

        if not broker or not getattr(broker, "is_configured", False):
            return []

        native_tf, factor = ALPACA_TF_MAP[timeframe]
        t0 = time.time()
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

        if len(self._cache) >= self._max_cache_entries:
            oldest_key = min(self._cache.keys(), key=lambda k: self._cache[k][0])
            self._cache.pop(oldest_key, None)
        self._cache[cache_key] = (now_epoch, result)
        return result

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

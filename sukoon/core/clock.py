"""
Project Sukoon — Clock Abstraction
Provides deterministic time virtualization for live, paper, and historical replay backtests.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Optional
try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore


class SukoonClock:
    """Clock provider allowing seamless switching between wall-clock UTC and simulated replay time."""

    def __init__(self, simulated_start_utc: Optional[datetime] = None) -> None:
        self._simulated_time: Optional[datetime] = simulated_start_utc
        self._is_simulated = simulated_start_utc is not None

    def now(self) -> datetime:
        if self._is_simulated and self._simulated_time is not None:
            return self._simulated_time
        return datetime.now(timezone.utc)

    def now_iso(self) -> str:
        return self.now().isoformat()

    def advance_to(self, target_time: datetime) -> None:
        """Advance simulated time monotonically. Rejects backwards jumps."""
        if not self._is_simulated:
            raise RuntimeError("Cannot advance clock when running in live wall-clock mode.")
        if self._simulated_time and target_time < self._simulated_time:
            raise ValueError(f"Clock cannot move backwards from {self._simulated_time} to {target_time}.")
        self._simulated_time = target_time

    def set_live(self) -> None:
        """Return clock to live system UTC time."""
        self._is_simulated = False
        self._simulated_time = None

    @property
    def is_simulated(self) -> bool:
        return self._is_simulated


class USMarketCalendar:
    """Accurately calculates US Stock Market (NYSE/NASDAQ) trading status,
    automatically handling Daylight Saving Time (EST vs EDT) and converting
    between US Eastern, UTC, and Indian Standard Time (IST) deterministically."""

    # Regular Trading Hours (RTH): 9:30 AM to 4:00 PM Eastern Time
    RTH_OPEN = time(9, 30)
    RTH_CLOSE = time(16, 0)

    # Pre-market: 4:00 AM to 9:30 AM Eastern
    PRE_OPEN = time(4, 0)
    # Post-market: 4:00 PM to 8:00 PM Eastern
    POST_CLOSE = time(20, 0)

    INDIA_TZ = timezone(timedelta(hours=5, minutes=30))
    _official_calendar_cache: Dict[str, tuple] = {}

    @classmethod
    def parse_alpaca_calendar_session(cls, entry: Dict[str, Any], expected_date_et: str) -> tuple[time, time]:
        """Validates a single Alpaca /v2/calendar row for expected_date_et and returns (open_time, close_time)."""
        if not isinstance(entry, dict):
            raise ValueError("INVALID_CALENDAR_ENTRY: expected dict")
        d_str = str(entry.get("date") or "").strip()
        try:
            parsed_d = date.fromisoformat(d_str)
        except Exception:
            raise ValueError(f"INVALID_CALENDAR_DATE: {d_str!r}")
        if parsed_d.isoformat() != expected_date_et:
            raise ValueError(f"CALENDAR_DATE_MISMATCH: expected={expected_date_et} got={d_str}")
        open_str = str(entry.get("open") or "").strip()
        close_str = str(entry.get("close") or "").strip()
        if len(open_str) != 5 or len(close_str) != 5 or open_str[2] != ":" or close_str[2] != ":":
            raise ValueError(f"INVALID_CALENDAR_SESSION_TIMES: open={open_str!r} close={close_str!r}")
        try:
            oh, om = int(open_str[:2]), int(open_str[3:])
            ch, cm = int(close_str[:2]), int(close_str[3:])
            open_t = time(oh, om)
            close_t = time(ch, cm)
        except Exception:
            raise ValueError(f"INVALID_CALENDAR_SESSION_TIMES: open={open_str!r} close={close_str!r}")
        if open_t >= close_t:
            raise ValueError(f"INVALID_CALENDAR_SESSION_ORDER: open={open_str} >= close={close_str}")
        return (open_t, close_t)

    @classmethod
    def update_exchange_calendar(cls, calendar_entries: list[Dict[str, Any]]) -> int:
        """Populates official exchange trading calendar entries from Alpaca /v2/calendar."""
        updated = 0
        for entry in calendar_entries or []:
            d_str = entry.get("date")
            open_str = entry.get("open")
            close_str = entry.get("close")
            if d_str and open_str and close_str:
                try:
                    oh, om = [int(x) for x in open_str.split(":")[:2]]
                    ch, cm = [int(x) for x in close_str.split(":")[:2]]
                    cls._official_calendar_cache[d_str] = (time(oh, om), time(ch, cm))
                    updated += 1
                except Exception:
                    pass
        return updated

    @classmethod
    def clear_exchange_calendar_cache(cls) -> None:
        cls._official_calendar_cache.clear()

    @classmethod
    def is_us_dst(cls, dt_utc: datetime) -> bool:
        """Calculates whether US Eastern Time is in Daylight Saving Time (EDT, UTC-4) or Standard Time (EST, UTC-5)."""
        year = dt_utc.year
        # Second Sunday in March at 02:00 local (07:00 UTC)
        mar1 = datetime(year, 3, 1, tzinfo=timezone.utc)
        second_sun_mar = mar1 + timedelta(days=(6 - mar1.weekday()) % 7 + 7)
        dst_start = datetime(year, 3, second_sun_mar.day, 7, 0, tzinfo=timezone.utc)

        # First Sunday in November at 02:00 local (06:00 UTC)
        nov1 = datetime(year, 11, 1, tzinfo=timezone.utc)
        first_sun_nov = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
        dst_end = datetime(year, 11, first_sun_nov.day, 6, 0, tzinfo=timezone.utc)

        return dst_start <= dt_utc < dst_end

    @classmethod
    def get_eastern_tz(cls, dt_utc: datetime) -> Any:
        if ZoneInfo is not None:
            try:
                return ZoneInfo("America/New_York")
            except Exception:
                pass
        offset_hours = -4 if cls.is_us_dst(dt_utc) else -5
        return timezone(timedelta(hours=offset_hours))

    @staticmethod
    def _easter_sunday(year: int) -> date:
        """Computus (Anonymous Gregorian algorithm) for Easter Sunday."""
        a = year % 19
        b = year // 100
        c = year % 100
        d = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i = c // 4
        k = c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l) // 451
        month = (h + l - 7 * m + 114) // 31
        day = ((h + l - 7 * m + 114) % 31) + 1
        return date(year, month, day)

    @classmethod
    def _observed_fixed_holidays(cls, year: int) -> set:
        """Fixed NYSE holidays with Sat->Fri, Sun->Mon observed shifts."""
        observed = set()
        for m, d in ((1, 1), (6, 19), (7, 4), (12, 25)):
            dt = date(year, m, d)
            if dt.weekday() == 5:  # Saturday -> Friday
                observed.add(dt - timedelta(days=1))
            elif dt.weekday() == 6:  # Sunday -> Monday
                observed.add(dt + timedelta(days=1))
            else:
                observed.add(dt)
        # Handle Dec 31 observed New Year's Day when Jan 1 of next year is Saturday
        next_ny = date(year + 1, 1, 1)
        if next_ny.weekday() == 5:
            observed.add(date(year, 12, 31))
        return observed

    @classmethod
    def is_us_market_holiday(cls, d: Any) -> bool:
        """Checks NYSE/NASDAQ holidays including Good Friday and Sat->Fri/Sun->Mon observed holidays."""
        if d.weekday() >= 5:
            return True
        d_date = d if isinstance(d, date) and not isinstance(d, datetime) else d.date()
        # Observed fixed holidays (New Year, Juneteenth, July 4, Christmas)
        if d_date in cls._observed_fixed_holidays(d_date.year):
            return True
        # Good Friday (Easter Sunday - 2 days)
        if d_date == (cls._easter_sunday(d_date.year) - timedelta(days=2)):
            return True
        m, day, w = d_date.month, d_date.day, d_date.weekday()
        # Thanksgiving (4th Thursday of Nov)
        if m == 11 and w == 3 and 22 <= day <= 28:
            return True
        # MLK (3rd Mon Jan), Presidents (3rd Mon Feb), Labor (1st Mon Sep)
        if m == 1 and w == 0 and 15 <= day <= 21:
            return True
        if m == 2 and w == 0 and 15 <= day <= 21:
            return True
        if m == 9 and w == 0 and 1 <= day <= 7:
            return True
        # Memorial Day (last Mon May)
        if m == 5 and w == 0 and day >= 25:
            return True
        return False

    @classmethod
    def is_early_close_day(cls, d: Any) -> bool:
        """Detects NYSE/NASDAQ 13:00 ET early-close sessions (day after Thanksgiving, Jul 3, Dec 24)."""
        if cls.is_us_market_holiday(d):
            return False
        m, day, w = d.month, d.day, d.weekday()
        # Day after Thanksgiving (Friday Nov 23-29)
        if m == 11 and w == 4 and 23 <= day <= 29:
            return True
        if (m, day) in {(7, 3), (12, 24)} and w < 5:
            return True
        return False

    @classmethod
    def get_session_bounds_et(cls, d: Any) -> Optional[tuple]:
        """Returns (RTH_OPEN, RTH_CLOSE) for date d in Eastern Time, or None on holidays/weekends."""
        d_date = d if isinstance(d, date) and not isinstance(d, datetime) else d.date()
        d_str = d_date.isoformat()
        if cls._official_calendar_cache:
            if d_str in cls._official_calendar_cache:
                return cls._official_calendar_cache[d_str]
            if cls.is_us_market_holiday(d_date):
                return None
        if cls.is_us_market_holiday(d_date):
            return None
        rth_close = time(13, 0) if cls.is_early_close_day(d_date) else cls.RTH_CLOSE
        return (cls.RTH_OPEN, rth_close)

    @classmethod
    def current_status(cls, at_utc: Optional[datetime] = None) -> Dict[str, Any]:
        dt_utc = at_utc or datetime.now(timezone.utc)
        dst_active = cls.is_us_dst(dt_utc)
        tz_name = "EDT" if dst_active else "EST"
        eastern_tz = cls.get_eastern_tz(dt_utc)

        dt_eastern = dt_utc.astimezone(eastern_tz)
        dt_india = dt_utc.astimezone(cls.INDIA_TZ)

        weekday = dt_eastern.weekday()  # 0 = Monday, 6 = Sunday
        is_weekend = weekday >= 5
        is_holiday = (not is_weekend) and cls.is_us_market_holiday(dt_eastern.date())
        is_early = cls.is_early_close_day(dt_eastern.date())
        rth_close_today = time(13, 0) if is_early else cls.RTH_CLOSE
        curr_time = dt_eastern.time()

        if is_weekend:
            phase = "WEEKEND_CLOSED"
            is_open = False
        elif is_holiday:
            phase = "HOLIDAY"
            is_open = False
        elif cls.RTH_OPEN <= curr_time < rth_close_today:
            phase = "EARLY_CLOSE" if is_early else "REGULAR_MARKET_OPEN"
            is_open = True
        elif cls.PRE_OPEN <= curr_time < cls.RTH_OPEN:
            phase = "PRE_MARKET"
            is_open = False
        elif rth_close_today <= curr_time < cls.POST_CLOSE:
            phase = "AFTER_HOURS"
            is_open = False
        else:
            phase = "OVERNIGHT_CLOSED"
            is_open = False

        ist_open = "19:00 IST" if dst_active else "20:00 IST"
        ist_close = "01:30 IST" if dst_active else "02:30 IST"

        return {
            "is_regular_market_open": is_open,
            "market_phase": phase,
            "us_eastern_time": f"{dt_eastern.strftime('%Y-%m-%d %H:%M:%S')} {tz_name}",
            "indian_standard_time": dt_india.strftime("%Y-%m-%d %H:%M:%S IST"),
            "utc_time": dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "regular_hours_us": "09:30 - 16:00 Eastern",
            "regular_hours_ist": f"{ist_open} - {ist_close}",
            "is_dst_active": dst_active,
            "time_zone_difference": "India is 10.5 hours ahead of US EST (or 9.5 hours ahead of EDT)"
        }

"""
calendar_utils.py - Exchange Trading Holiday & Dynamic Strategy Lifecycle Resolver.

Dynamically determines NIFTY 50 trading holidays and aligns weekly options strategy
milestones according to exchange operating schedules:
1. Normal week:
   - Monday (15:30 IST): Strategy Closing Day.
   - Tuesday (09:30 IST): Strategy Beginning Day.
2. Monday Holiday shift:
   - Monday: Closed (Holiday).
   - Tuesday (pre-open): Deferred Strategy Closing Day for the prior cycle.
   - Tuesday (09:31 IST): Strategy Beginning Day for the fresh cycle (no shift).
3. Tuesday Holiday shift:
   - Monday (15:30 IST): Strategy Closing Day.
   - Tuesday: Closed (Holiday).
   - Wednesday (09:30 IST): Deferred Strategy Beginning Day for the fresh cycle.
"""

import os
import sys
import json
import logging
from datetime import date, datetime, timedelta
from typing import Optional, Set

import requests

logger = logging.getLogger("calendar_utils")

# In-memory cache for resolved holiday status: "YYYY-MM-DD" -> bool
_HOLIDAY_CACHE = {}

# Known fallback NSE / NFO trading holidays (2025 - 2027)
# Used as immediate offline fallback if the Upstox API is unreachable.
KNOWN_NSE_HOLIDAYS: Set[str] = {
    # 2026 Holidays
    "2026-01-26",  # Republic Day
    "2026-03-03",  # Holi
    "2026-03-20",  # Id-Ul-Fitr
    "2026-04-03",  # Good Friday
    "2026-04-14",  # Dr. Baba Saheb Ambedkar Jayanti
    "2026-05-01",  # Maharashtra Day
    "2026-05-27",  # Bakri Id
    "2026-08-15",  # Independence Day
    "2026-09-14",  # Ganesh Chaturthi (Next Monday)
    "2026-10-02",  # Mahatma Gandhi Jayanti
    "2026-10-20",  # Dussehra
    "2026-11-09",  # Diwali Laxmi Pujan
    "2026-11-10",  # Diwali Balipratipada
    "2026-11-24",  # Gurunanak Jayanti
    "2026-12-25",  # Christmas
}


def check_nse_holiday(target_date: Optional[date] = None) -> bool:
    """
    Determines whether a given calendar date is an NSE trading holiday or weekend.

    Args:
        target_date: The date to inspect. Defaults to today's local date.

    Returns:
        True if the market is closed (Weekend or Holiday), False if it is an active trading day.
    """
    ref_date = target_date if target_date else date.today()
    date_str = ref_date.strftime("%Y-%m-%d")

    # 1. Weekends (Saturday=5, Sunday=6) are always non-trading
    if ref_date.weekday() >= 5:
        return True

    # 2. Check in-memory cache
    if date_str in _HOLIDAY_CACHE:
        return _HOLIDAY_CACHE[date_str]

    # 3. Query Upstox Free Public Holiday Endpoint (no auth required)
    url = f"https://api.upstox.com/v2/market/holidays/{date_str}"
    headers = {"Accept": "application/json"}

    try:
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            payload = resp.json()
            holidays = payload.get("data", [])
            for h in holidays:
                closed = h.get("closed_exchanges", [])
                if "NSE" in closed or "NFO" in closed:
                    logger.info(f"NSE holiday confirmed via Upstox API for {date_str}: {h.get('description')}")
                    _HOLIDAY_CACHE[date_str] = True
                    return True
            # Not closed on NSE
            _HOLIDAY_CACHE[date_str] = False
            return False
    except Exception as e:
        logger.debug(f"Upstox holiday API check failed for {date_str} ({e}); falling back to static calendar.")

    # 4. Fallback to curated static exchange holiday set
    is_known_holiday = date_str in KNOWN_NSE_HOLIDAYS
    _HOLIDAY_CACHE[date_str] = is_known_holiday
    return is_known_holiday


def is_strategy_closing_day(target_date: Optional[date] = None) -> bool:
    """
    Returns True if target_date is the strategy closing day:
    - Normal week: Monday (if not a holiday).
    - Monday holiday week: Tuesday (deferred close of the previous cycle).
    """
    today = target_date if target_date else date.today()

    if check_nse_holiday(today):
        return False

    if today.weekday() == 0:
        return True

    # If today is Tuesday and Monday was an exchange holiday, Tuesday closes the prior cycle
    if today.weekday() == 1:
        monday = today - timedelta(days=1)
        if check_nse_holiday(monday):
            return True

    return False


def is_strategy_start_day(target_date: Optional[date] = None) -> bool:
    """
    Returns True if target_date is the strategy beginning day:
    - Normal week (and Monday holiday week): Tuesday (if open).
    - Tuesday holiday week (Scenario-2): Wednesday (if open).
    """
    today = target_date if target_date else date.today()

    if check_nse_holiday(today):
        return False

    weekday = today.weekday()

    # Tuesday open is always the start day
    if weekday == 1:
        return True

    # Wednesday open is start day ONLY IF Tuesday was an exchange holiday (Scenario-2)
    if weekday == 2:
        tuesday = today - timedelta(days=1)
        if check_nse_holiday(tuesday):
            logger.info(f"Tuesday was an NSE holiday. Wednesday ({today}) is active Strategy Beginning Day.")
            return True

    return False


def get_strategy_cycle_role(target_date: Optional[date] = None) -> str:
    """
    Returns the designated role for target_date in the strategy lifecycle:
    - 'HOLIDAY': Market closed.
    - 'START_DAY': Strategy begins today (Tuesday, or Wednesday if Tuesday holiday).
    - 'CLOSING_DAY': Strategy closes today (Monday, or Tuesday deferred if Monday holiday).
    - 'REGULAR_DAY': Mid-cycle holding day.
    """
    today = target_date if target_date else date.today()

    if check_nse_holiday(today):
        return "HOLIDAY"

    # Start day takes precedence on Tuesday so new cycle setup runs during market hours
    if is_strategy_start_day(today):
        return "START_DAY"

    if is_strategy_closing_day(today):
        return "CLOSING_DAY"

    return "REGULAR_DAY"


def is_thursday_strategy_start_day(target_date: Optional[date] = None) -> bool:
    """
    Returns True if target_date is the start day for the 3-day Thursday strategy track:
    - Normal week: Thursday (if open).
    - Thursday holiday week: Friday (if open and Thursday was an NSE holiday).
    """
    today = target_date if target_date else date.today()

    if check_nse_holiday(today):
        return False

    weekday = today.weekday()

    # Thursday open is standard start day
    if weekday == 3:
        return True

    # Friday open is deferred start day ONLY IF Thursday was an exchange holiday
    if weekday == 4:
        thursday = today - timedelta(days=1)
        if check_nse_holiday(thursday):
            logger.info(f"Thursday was an NSE holiday. Friday ({today}) is active 3-Day Strategy Start Day.")
            return True

    return False


def is_thursday_strategy_active_day(target_date: Optional[date] = None) -> bool:
    """
    Returns True if target_date is an active operating day for the Thursday 3-day track.
    Active days: Thursday (3), Friday (4), and Monday (0) [or deferred Tuesday (1) if Monday holiday].
    Returns False on normal Tuesdays (1) and Wednesdays (2), weekends, or holidays.
    """
    today = target_date if target_date else date.today()

    if check_nse_holiday(today):
        return False

    weekday = today.weekday()
    # Thursday (3) or Friday (4)
    if weekday in (3, 4):
        return True

    # Monday (0) is closing day
    if weekday == 0:
        return True

    # Tuesday (1) is only active if Monday was an exchange holiday (deferred close)
    if weekday == 1:
        monday = today - timedelta(days=1)
        if check_nse_holiday(monday):
            return True

    return False


def is_opening_volatility_window_ist(
    ref_dt: Optional[datetime] = None,
    redis_client=None,
) -> bool:
    """
    Return True during the IST opening volatility window on active NSE weekdays
    (09:15:00 through the configured end minute inclusive, default 09:35:59 IST).

    The cutoff minute is read dynamically via ``config.get_opening_window_end_ist``
    (Redis ``OPENING_WINDOW_END_IST`` -> .env -> default 09:35). Returns False on
    weekends, exchange holidays, or outside the configured window.
    """
    from datetime import timezone
    from config import get_opening_window_end_ist
    try:
        from zoneinfo import ZoneInfo
        ist_tz = ZoneInfo("Asia/Kolkata")
    except ImportError:
        import pytz
        ist_tz = pytz.timezone("Asia/Kolkata")

    now = ref_dt or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(ist_tz)

    if now_ist.weekday() >= 5 or check_nse_holiday(now_ist.date()):
        return False

    end_hm = get_opening_window_end_ist(redis_client=redis_client)
    hm = (now_ist.hour, now_ist.minute)
    return (9, 15) <= hm <= end_hm


def get_thursday_strategy_cycle_role(target_date: Optional[date] = None) -> str:
    """
    Returns designated role for target_date in the 3-day Thursday strategy lifecycle:
    - 'HOLIDAY': Market closed.
    - 'START_DAY': Thursday (or Friday if Thursday was a holiday).
    - 'CLOSING_DAY': Monday (or Tuesday if Monday was a holiday).
    - 'REGULAR_DAY': Friday (holding day when Thursday was start day).
    - 'OFF_CYCLE': Tuesday/Wednesday (reserved for master Tuesday strategy).
    """
    today = target_date if target_date else date.today()

    if check_nse_holiday(today):
        return "HOLIDAY"

    if is_thursday_strategy_start_day(today):
        return "START_DAY"

    if is_strategy_closing_day(today):
        return "CLOSING_DAY"

    if today.weekday() == 4:
        return "REGULAR_DAY"

    return "OFF_CYCLE"

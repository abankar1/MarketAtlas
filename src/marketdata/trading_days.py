"""
Trading-day helpers shared by the dashboard, the importer and the research tools.

No Streamlit imports, so command-line code can use them.
"""
from __future__ import annotations

import datetime as dt

import pandas as pd

try:
    from zoneinfo import ZoneInfo

    ET: dt.tzinfo = ZoneInfo("America/New_York")
except Exception:  # no tz database: 4pm ET is 21:00 UTC in winter
    ET = dt.timezone(dt.timedelta(hours=-5))


def close_time(day: dt.date) -> dt.datetime:
    """4pm New York time on `day`, when the regular session closes."""
    return dt.datetime.combine(day, dt.time(16, 0), tzinfo=ET)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    """The nth (1 = first) given weekday (Monday = 0) of a month."""
    first = dt.date(year, month, 1)
    return first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _good_friday(year: int) -> dt.date:
    """Two days before Easter Sunday (Gregorian computus)."""
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    month, day = divmod(h + k - 7 * m + 114, 31)
    return dt.date(year, month, day + 1) - dt.timedelta(days=2)


def market_holidays(year: int) -> set[dt.date]:
    """
    Full-day US stock market holidays in `year`, under the current rules
    (Juneteenth from 2022). One-off closures, such as days of mourning,
    aren't included.
    """
    last_may = dt.date(year, 5, 31)
    days = {
        _nth_weekday(year, 1, 0, 3),    # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),    # Presidents' Day
        _good_friday(year),
        last_may - dt.timedelta(days=last_may.weekday()),  # Memorial Day
        _nth_weekday(year, 9, 0, 1),    # Labor Day
        _nth_weekday(year, 11, 3, 4),   # Thanksgiving
    }
    fixed = [(1, 1), (7, 4), (12, 25)] + ([(6, 19)] if year >= 2022 else [])
    for month, day in fixed:
        d = dt.date(year, month, day)
        if d.weekday() == 6:
            d += dt.timedelta(days=1)
        elif d.weekday() == 5:
            # A Saturday New Year's Day isn't moved to the Friday before.
            if (month, day) == (1, 1):
                continue
            d -= dt.timedelta(days=1)
        days.add(d)
    return days


def is_market_closed(day: dt.date) -> bool:
    """True on weekends and full-day US stock market holidays."""
    return day.weekday() >= 5 or day in market_holidays(day.year)


def biggest_move(moves: pd.DataFrame) -> pd.Series | None:
    """The row with the largest absolute change_pct, or None."""
    m = moves.dropna(subset=["change_pct"])
    if m.empty:
        return None
    return m.loc[m["change_pct"].abs().idxmax()]


def utc_day_bounds(date_from: dt.date, date_to: dt.date) -> dict[str, dt.datetime]:
    """
    {ts_from, ts_to} for `ts >= ts_from AND ts < ts_to`: midnight UTC on
    date_from up to (not including) midnight UTC after date_to.
    """
    utc = dt.timezone.utc
    return {
        "ts_from": dt.datetime.combine(date_from, dt.time(), tzinfo=utc),
        "ts_to": dt.datetime.combine(date_to + dt.timedelta(days=1), dt.time(), tzinfo=utc),
    }

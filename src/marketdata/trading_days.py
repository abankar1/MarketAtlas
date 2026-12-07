"""
Trading-day helpers shared by the dashboard and the research tools.

No Streamlit imports, so command-line code (src/research) can use them.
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

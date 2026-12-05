"""Headlines-that-day helpers: picking the day and the news window."""
import datetime as dt

import pandas as pd

from src.dashboard.day_news import biggest_move, close_time, day_label


def _moves(changes):
    days = [dt.date(2026, 12, d) for d in (4, 3, 2)]
    return pd.DataFrame({
        "date": days,
        "prev_date": [dt.date(2026, 12, 3), dt.date(2026, 12, 2), dt.date(2026, 12, 1)],
        "close": [100.0, 101.0, 102.0],
        "change_pct": changes,
    })


def test_biggest_move_uses_absolute_change():
    row = biggest_move(_moves([1.2, -4.5, 3.0]))
    assert row["date"] == dt.date(2026, 12, 3)


def test_biggest_move_skips_missing_and_empty():
    assert biggest_move(_moves([None, None, None])) is None
    assert biggest_move(_moves([None, 2.0, None]))["date"] == dt.date(2026, 12, 3)


def test_day_label():
    row = _moves([1.234, 0.0, 0.0]).iloc[0]
    assert day_label(row) == "Fri, Dec 4 · +1.2%"


def test_close_time_is_4pm_new_york():
    winter = close_time(dt.date(2026, 12, 3)).astimezone(dt.timezone.utc)
    summer = close_time(dt.date(2026, 7, 1)).astimezone(dt.timezone.utc)
    assert (winter.hour, summer.hour) == (21, 20)

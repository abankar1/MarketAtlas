"""Market holiday rules and the importer's filler-row check (no network, no DB)."""
from __future__ import annotations

import datetime as dt

import pytest

from src.marketdata.trading_days import is_market_closed, market_holidays
from src.services.daily_bar_importer import _is_real_bar


def _days(year, *month_days):
    return {dt.date(year, m, d) for m, d in month_days}


@pytest.mark.parametrize(
    "year, expected",
    [
        (2021, _days(2021, (1, 1), (1, 18), (2, 15), (4, 2), (5, 31), (7, 5), (9, 6), (11, 25), (12, 24))),
        # 1 January 2022 was a Saturday: no New Year's holiday that year.
        (2022, _days(2022, (1, 17), (2, 21), (4, 15), (5, 30), (6, 20), (7, 4), (9, 5), (11, 24), (12, 26))),
        (2024, _days(2024, (1, 1), (1, 15), (2, 19), (3, 29), (5, 27), (6, 19), (7, 4), (9, 2), (11, 28), (12, 25))),
        (2026, _days(2026, (1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19), (7, 3), (9, 7), (11, 26), (12, 25))),
    ],
)
def test_market_holidays(year, expected):
    assert market_holidays(year) == expected


def test_half_days_and_new_years_eve_are_open():
    assert not is_market_closed(dt.date(2026, 12, 24))
    assert not is_market_closed(dt.date(2021, 12, 31))
    assert is_market_closed(dt.date(2026, 12, 26))  # Saturday


def _bar(day, o=10.0, h=11.0, low=9.0, c=10.5, volume=1000):
    return {"date": f"{day}T00:00:00+0000", "open": o, "high": h, "low": low, "close": c, "volume": volume}


def test_filler_rows_are_dropped():
    assert _is_real_bar(_bar("2026-12-24"))
    assert not _is_real_bar(_bar("2026-12-25", 10, 10, 10, 10, None))
    assert not _is_real_bar(_bar("2026-12-25"))                       # closed day
    assert not _is_real_bar(_bar("2026-12-03", 10, 10, 10, 10, 0))    # no trading
    assert _is_real_bar(_bar("2026-12-03", volume=None))              # only volume missing
    assert _is_real_bar(_bar("2026-12-03", 10, 10, 10, 10, 50))
    assert _is_real_bar({"date": "2026-12-03T00:00:00+0000", "adj_close": 1.0})
    assert not _is_real_bar({"close": 1.0})                           # no date

"""
Split adjustment for stored bars.

Marketstack adjusts older bars for a split only in data it serves after the
split. Bars we stored before the split keep their old-scale adj_* values, so
returns that span the split come out wrong (an 8:1 split shows as -87.5%).

This module finds those stale rows and rescales them locally from the stored
`split_factor`, without refetching history:

    adj_open/high/low/close  /= factor
    adj_volume               *= factor

Detection works on adj_close continuity, row by row, because Marketstack data
is patchy: the split row's date can be days or months after the real jump
in adj_close, and a few rows just before the split may already have been
refetched on the new scale (SNDK: Nov 19 adjusted, Nov 18 and older not).

For each split, newest first, walk back from the split row comparing each
row with its newer neighbour (as already corrected):
  - a jump close to the split factor starts a stale block (only within
    WINDOW_DAYS before the split row, so an old crash isn't mistaken for it);
  - a stale block ends when a row is back on the corrected scale;
  - the walk stops at a gap longer than MAX_GAP_DAYS (e.g. a reused ticker).

After a fix the series is continuous, so running it again finds nothing.
Factors closer to 1 than MIN_FACTOR (spin-off adjustments such as 1.03) are
skipped: a normal daily move is as large as the factor, so the jump can't be
told apart from noise.

Key functions:
    find_stale_rows(bars, split_dates=None) -> {ts: divisor}
    load_bars(conn, symbol) -> list[Bar]
    apply_rescale(conn, symbol, divisors) -> int
    fix_symbol(conn, symbol, split_dates=None) -> {ts: divisor}
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from typing import Iterable, NamedTuple

MIN_FACTOR = 1.5
BAND = math.log(1.15)      # a jump within ±15% of the factor counts as a split jump
WINDOW_DAYS = 366
MAX_GAP_DAYS = 30


class Bar(NamedTuple):
    ts: dt.datetime
    adj_close: float | None
    split_factor: float | None


def utc_date(ts: dt.datetime) -> dt.date:
    """Trading date of a bar timestamp (bars are stored at 00:00 UTC)."""
    if ts.tzinfo is not None:
        ts = ts.astimezone(dt.timezone.utc)
    return ts.date()


def is_detectable(factor: float | None) -> bool:
    """True for split factors large enough to detect from a price jump."""
    if factor is None or factor <= 0:
        return False
    return abs(math.log(factor)) >= math.log(MIN_FACTOR)


def find_stale_rows(
    bars: list[Bar], split_dates: Iterable[dt.date] | None = None
) -> dict[dt.datetime, float]:
    """
    Return {ts: divisor} for rows whose adj_* values are on a pre-split
    scale. Divide adj prices by the divisor and multiply adj_volume by it.
    A row missing several splits gets the product of their factors.

    `bars` must be one symbol's rows sorted by ts. With `split_dates`, only
    splits on those dates are checked (the importer passes just-imported
    splits); otherwise every detectable split is.
    """
    wanted = set(split_dates) if split_dates is not None else None
    divisor = [1.0] * len(bars)

    def corrected(i: int) -> float | None:
        v = bars[i].adj_close
        return v / divisor[i] if v is not None and v > 0 else None

    splits = [
        i
        for i, b in enumerate(bars)
        if is_detectable(b.split_factor)
        and (wanted is None or utc_date(b.ts) in wanted)
    ]

    for s in reversed(splits):  # newest first
        factor = bars[s].split_factor
        log_f = math.log(factor)
        band = min(BAND, abs(log_f) / 2)
        anchor = corrected(s)
        stale = False
        for i in range(s - 1, -1, -1):
            if (bars[i + 1].ts - bars[i].ts).days > MAX_GAP_DAYS:
                break
            value = corrected(i)
            if value is None:
                continue
            if anchor is None:
                anchor = value
                continue
            jump = math.log(value / anchor)
            if stale:
                if abs(jump) < band:
                    stale = False  # back on the adjusted scale
            elif (
                (bars[s].ts - bars[i].ts).days <= WINDOW_DAYS
                and abs(jump - log_f) < band
            ):
                stale = True
            if stale:
                divisor[i] *= factor
                anchor = value / factor
            else:
                anchor = value

    return {b.ts: d for b, d in zip(bars, divisor) if d != 1.0}


def load_bars(conn, symbol: str) -> list[Bar]:
    q = """
        SELECT ts, adj_close, split_factor
        FROM public.daily_bars
        WHERE symbol = %s
        ORDER BY ts
    """
    with conn.cursor() as cur:
        cur.execute(q, (symbol,))
        return [Bar(*r) for r in cur.fetchall()]


_RESCALE_SQL = """
    UPDATE public.daily_bars
    SET adj_open = adj_open / %(d)s,
        adj_high = adj_high / %(d)s,
        adj_low = adj_low / %(d)s,
        adj_close = adj_close / %(d)s,
        adj_volume = adj_volume * %(d)s
    WHERE symbol = %(symbol)s AND ts = ANY(%(ts)s)
"""


def apply_rescale(conn, symbol: str, divisors: dict[dt.datetime, float]) -> int:
    """Rescale the given rows (one UPDATE per divisor). Does not commit."""
    by_divisor: dict[float, list[dt.datetime]] = defaultdict(list)
    for ts, d in divisors.items():
        by_divisor[d].append(ts)
    n = 0
    with conn.cursor() as cur:
        for d, ts_list in by_divisor.items():
            cur.execute(_RESCALE_SQL, {"d": d, "symbol": symbol, "ts": ts_list})
            n += cur.rowcount
    return n


def fix_symbol(
    conn, symbol: str, split_dates: Iterable[dt.date] | None = None
) -> dict[dt.datetime, float]:
    """Find and rescale stale rows for one symbol. Does not commit."""
    divisors = find_stale_rows(load_bars(conn, symbol), split_dates)
    if divisors:
        apply_rescale(conn, symbol, divisors)
    return divisors

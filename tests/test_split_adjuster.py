"""Tests for split detection / rescaling (no network, no DB)."""
from __future__ import annotations

import datetime as dt

from src.services import daily_bar_importer as importer_mod
from src.services import split_adjuster
from src.services.daily_bar_importer import DailyBarImporter
from src.services.split_adjuster import Bar, find_stale_rows

UTC = dt.timezone.utc
START = dt.date(2026, 1, 5)


def _series(points: list[tuple[float, float]], start: dt.date = START) -> list[Bar]:
    """Weekday bars from (adj_close, split_factor) pairs."""
    bars, d = [], start
    for close, factor in points:
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        bars.append(Bar(dt.datetime.combine(d, dt.time(), tzinfo=UTC), close, factor))
        d += dt.timedelta(days=1)
    return bars


def _apply(bars: list[Bar], divisors: dict) -> list[Bar]:
    return [b._replace(adj_close=b.adj_close / divisors.get(b.ts, 1.0)) for b in bars]


def _flat(price: float, n: int) -> list[tuple[float, float]]:
    return [(price * (1 + 0.01 * (i % 3 - 1)), 1.0) for i in range(n)]


def test_stale_rows_before_split_are_rescaled_but_refetched_row_is_not():
    # SNDK pattern: old-scale history, one overlap row already adjusted,
    # then the 8:1 split row.
    bars = _series(_flat(800, 20) + [(94.4, 1.0), (79.2, 8.0), (80.0, 1.0)])
    div = find_stale_rows(bars)
    assert set(div) == {b.ts for b in bars[:20]}
    assert set(div.values()) == {8.0}


def test_already_adjusted_history_is_left_alone():
    bars = _series(_flat(100, 30) + [(101.0, 4.0)] + _flat(100, 5))
    assert find_stale_rows(bars) == {}


def test_jump_before_the_split_row_is_found():
    # KLAC pattern: the scale switches months before the dated split row.
    bars = _series(_flat(1300, 10) + _flat(140, 80) + [(142.0, 10.0)])
    div = find_stale_rows(bars)
    assert set(div) == {b.ts for b in bars[:10]}


def test_reverse_split_multiplies_prices():
    bars = _series(_flat(9, 10) + [(44.0, 0.2)])
    div = find_stale_rows(bars)
    assert set(div.values()) == {0.2}
    fixed = _apply(bars, div)
    assert abs(fixed[9].adj_close - 45.0) < 1


def test_patchy_rows_already_on_new_scale_are_skipped():
    # MNST pattern: old, new, new, old, split row.
    bars = _series(_flat(94, 10) + [(47.0, 1.0), (45.2, 1.0), (91.4, 1.0), (45.5, 2.0)])
    div = find_stale_rows(bars)
    stale = {b.ts for b in bars[:10]} | {bars[12].ts}
    assert set(div) == stale


def test_two_splits_compound():
    bars = _series(_flat(400, 10) + [(100.0, 4.0)] + _flat(100, 10) + [(50.0, 2.0)])
    div = find_stale_rows(bars)
    assert {div[b.ts] for b in bars[:10]} == {8.0}
    assert {div[b.ts] for b in bars[11:21]} == {2.0}


def test_running_twice_finds_nothing():
    bars = _series(_flat(94, 10) + [(47.0, 1.0), (91.4, 1.0), (45.5, 2.0)])
    fixed = _apply(bars, find_stale_rows(bars))
    assert find_stale_rows(fixed) == {}


def test_old_crash_outside_window_is_not_a_split():
    # A real 50% drop two years before an already-adjusted 2:1 split.
    pts = _flat(100, 5) + _flat(50, 600) + [(50.0, 2.0)]
    assert find_stale_rows(_series(pts)) == {}


def test_walk_stops_at_long_gap():
    old = _series(_flat(800, 5), start=dt.date(2016, 1, 4))
    new = _series(_flat(800, 5) + [(100.0, 8.0)])
    div = find_stale_rows(old + new)
    assert set(div) == {b.ts for b in new[:5]}


def test_small_factor_is_skipped():
    bars = _series(_flat(100, 10) + [(97.0, 1.03)])
    assert find_stale_rows(bars) == {}


def test_split_dates_limits_which_splits_are_checked():
    bars = _series(_flat(400, 10) + [(100.0, 4.0)] + _flat(100, 10) + [(50.0, 2.0)])
    div = find_stale_rows(bars, split_dates=[bars[-1].ts.date()])
    assert set(div.values()) == {2.0}
    assert len(div) == 21


# ---------------------------------------------------------------------------
# Importer hook
# ---------------------------------------------------------------------------

class _Cursor:
    def __init__(self, stored):
        self._stored = stored

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, q, params):
        self._rows = [(ts, f) for ts, f in self._stored.items() if ts in params[1]]

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, stored=None):
        self.stored = stored or {}

    def cursor(self):
        return _Cursor(self.stored)

    def commit(self):
        pass


def _candles(split_factor):
    return [
        {"date": "2026-11-19T00:00:00+0000", "adj_close": 94.4, "split_factor": 1.0},
        {"date": "2026-11-20T00:00:00+0000", "adj_close": 79.2, "split_factor": split_factor},
    ]


def _patch(monkeypatch):
    calls = []
    monkeypatch.setattr(importer_mod.repositories, "upsert_asset", lambda c, r: None)
    monkeypatch.setattr(importer_mod.repositories, "upsert_daily_bars", lambda c, b: None)
    monkeypatch.setattr(
        split_adjuster, "fix_symbol",
        lambda conn, sym, dates: calls.append((sym, list(dates))) or {"x": 8.0},
    )
    return calls


def test_importer_rescales_on_new_split(monkeypatch):
    calls = _patch(monkeypatch)
    imp = DailyBarImporter(conn=_Conn(), client=None)
    imp._store("SNDK", _candles(8.0))
    assert calls == [("SNDK", [dt.date(2026, 11, 20)])]
    assert imp.split_fixes == [("SNDK", dt.date(2026, 11, 20), 1)]


def test_importer_skips_split_already_stored(monkeypatch):
    calls = _patch(monkeypatch)
    ts = dt.datetime(2026, 11, 20, tzinfo=UTC)
    imp = DailyBarImporter(conn=_Conn({ts: 8.0}), client=None)
    imp._store("SNDK", _candles(8.0))
    assert calls == []


def test_importer_ignores_bars_without_split(monkeypatch):
    calls = _patch(monkeypatch)
    imp = DailyBarImporter(conn=_Conn(), client=None)
    imp._store("SNDK", _candles(1.0))
    assert calls == []

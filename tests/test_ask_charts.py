"""Tests for src/dashboard/ask_charts.py — which results get which chart."""
import datetime as dt
from decimal import Decimal

import pandas as pd

from src.ai.query_templates import ChartHint
from src.dashboard.ask_charts import build_answer_chart


def _ranking(n=5):
    return pd.DataFrame({
        "symbol": [f"S{i}" for i in range(n)],
        "name": [f"Name {i}" for i in range(n)],
        "return_pct": [Decimal(str(3 - i)) for i in range(n)],
    })


def test_ranking_becomes_signed_bar_chart():
    fig = build_answer_chart(_ranking())
    bar = fig.data[0]
    assert bar.type == "bar" and bar.orientation == "h"
    assert list(bar.y) == ["S0", "S1", "S2", "S3", "S4"]   # table order kept
    colors = list(bar.marker.color)
    assert colors[0] != colors[-1]                         # up vs down
    assert bar.text[0] == "+3.00%"


def test_single_row_gets_no_chart():
    assert build_answer_chart(_ranking(1)) is None


def test_too_many_bars_gets_no_chart():
    assert build_answer_chart(_ranking(40)) is None


def test_scalar_result_gets_no_chart():
    df = pd.DataFrame({"avg_volume": [1.0, 2.0], "trading_days": [20, 20]})
    assert build_answer_chart(df) is None


def test_time_series_becomes_line_per_symbol():
    days = [dt.date(2026, 11, d) for d in range(1, 6)]
    df = pd.DataFrame({
        "date": days * 2,
        "symbol": ["AAA"] * 5 + ["BBB"] * 5,
        "close": [Decimal("10")] * 10,
        "change_pct": [Decimal("1")] * 10,
    })
    fig = build_answer_chart(df, ChartHint("line", x="date", y="close",
                                           series="symbol", y_multi="change_pct"))
    assert [t.name for t in fig.data] == ["AAA", "BBB"]
    assert fig.layout.yaxis.title.text == "% change"    # rebased, not price


def test_single_symbol_line_plots_price():
    df = pd.DataFrame({
        "date": [dt.date(2026, 11, d) for d in range(1, 6)],
        "symbol": ["AAA"] * 5,
        "close": [1.0, 2.0, 3.0, 2.0, 1.0],
        "change_pct": [0.0, 100.0, 200.0, 100.0, 0.0],
    })
    fig = build_answer_chart(df)          # no hint: guessed from columns
    assert len(fig.data) == 1 and fig.layout.yaxis.title.text == "Close"


def test_hint_none_suppresses_chart():
    assert build_answer_chart(_ranking(), ChartHint("none")) is None

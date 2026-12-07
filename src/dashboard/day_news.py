"""
"Headlines that day": what was in the news on a day a stock moved.

Shows one trading day's close-to-close move and up to three Marketaux
headlines about the stock published between the previous close and that
close. The wording is deliberately "headlines that day": the app shows
what was in the news, never claims it caused the move.

Used by Stock Detail (any day in the range) and the Heatmap movers (each
mover's largest daily move in the range). Headlines load only on a click,
so browsing never spends the Marketaux daily quota by itself.
"""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from src.dashboard.data import get_day_news_cached
from src.dashboard.news import render_article_card
from src.marketdata.news_client import NewsClientError
# Shared with the research tools; re-exported for existing imports.
from src.marketdata.trading_days import biggest_move, close_time  # noqa: F401


def day_label(row: pd.Series) -> str:
    """'Thu, Dec 3 · +2.4%'"""
    d = row["date"]
    return f"{d:%a, %b} {d.day} · {row['change_pct']:+.1f}%"


def render_day_headlines(symbol: str, row: pd.Series, token: str) -> None:
    """The day's move, then the headlines published between the two closes."""
    day, prev = row["date"], row["prev_date"]
    sym = html.escape(symbol)
    st.markdown(
        f"**{sym}** · {day:%a, %b} {day.day} close · "
        f"**{row['change_pct']:+.1f}%** vs the previous close"
    )
    try:
        articles = get_day_news_cached(token, symbol, close_time(prev), close_time(day))
    except NewsClientError as err:
        st.warning(str(err))
        return
    if not articles:
        st.caption(
            f"No headlines about {sym} between the {prev:%b} {prev.day} "
            f"and {day:%b} {day.day} closes."
        )
        return
    st.caption(
        f"Headlines about {sym} published between the {prev:%b} {prev.day} and "
        f"{day:%b} {day.day} closes. They show what was in the news that day, "
        "not necessarily why the price moved."
    )
    for a in articles:
        render_article_card(a)

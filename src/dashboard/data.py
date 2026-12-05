"""
Database queries and session-level caching for the MarketAtlas dashboard.

Public API
----------
connect(db_url)                                     psycopg connection factory
build_universe_sql(index_key)                       CTE SQL for a given index
fetch_treemap_data(conn, index_key, date_from, date_to)
fetch_available_date_bounds(db_url, index_key)      cached 60 s
get_treemap_data_cached(db_url, index_key, ...)     session LRU cache
get_ohlcv_cached(db_url, symbol, ...)               session LRU cache
get_news_cached(token, symbol, ...)                 process-wide @st.cache_data (12h TTL)
_get_session_cache()                                raw OrderedDict (for sidebar stats)
_get_ohlcv_cache()                                  raw OrderedDict (for cache clear)
"""
from __future__ import annotations

import datetime as dt
import sys
from collections import OrderedDict

import pandas as pd
import psycopg
from psycopg_pool import ConnectionPool
import streamlit as st

from src.db.repositories import fetch_ohlcv
from src.marketdata.news_client import NewsClient, build_request_url


# 12-hour TTL applied uniformly to every cache in this module — long enough to
# stay within Marketaux's 100/day budget across a working day, short enough that
# a dashboard left open overnight picks up the next daily DB sync on first use.
CACHE_TTL_SECONDS = 12 * 3600


def _ttl_bucket() -> int:
    """Integer bucket that flips every CACHE_TTL_SECONDS — used as a key suffix."""
    return int(dt.datetime.now().timestamp() // CACHE_TTL_SECONDS)


# ---------------------------------------------------------------------------
# DB connection
# ---------------------------------------------------------------------------

@st.cache_resource(show_spinner=False)
def _pool(db_url: str) -> ConnectionPool:
    """
    One small connection pool per process. Opening a TLS connection to
    Neon costs ~0.4s, several times a typical query, so reusing them makes
    uncached clicks noticeably faster. Idle connections close after four
    minutes so the Neon compute can still scale to zero.
    """
    return ConnectionPool(
        db_url,
        min_size=0,
        max_size=4,
        max_idle=240,
        check=ConnectionPool.check_connection,
        kwargs={"autocommit": True},
        open=True,
    )


def connect(db_url: str):
    """Borrow a pooled connection: `with connect(db_url) as conn: ...`."""
    return _pool(db_url).connection()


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


# ---------------------------------------------------------------------------
# Universe SQL helpers
# ---------------------------------------------------------------------------

def build_universe_sql(index_key: str) -> str:
    """Return a SELECT CTE fragment for the chosen index universe."""
    if index_key == "sp500":
        return """
        SELECT a.symbol,
               COALESCE(a.name, a.symbol) AS name,
               COALESCE(a.gics_sector, 'Unknown') AS group_name,
               'S&P 500' AS index_name
        FROM public.assets a
        JOIN public.sp500_constituents sc
          ON sc.symbol = a.symbol AND sc.is_active IS NOT FALSE
        """
    if index_key == "nasdaq100":
        return """
        SELECT a.symbol,
               COALESCE(a.name, a.symbol) AS name,
               COALESCE(a.gics_sector, 'Unknown') AS group_name,
               'NASDAQ-100' AS index_name
        FROM public.assets a
        JOIN public.nasdaq100_constituents nc
          ON nc.symbol = a.symbol AND nc.is_active IS NOT FALSE
        """
    if index_key == "dow30":
        return """
        SELECT a.symbol,
               COALESCE(a.name, a.symbol) AS name,
               COALESCE(a.gics_sector, 'Unknown') AS group_name,
               'Dow 30' AS index_name
        FROM public.assets a
        JOIN public.dow30_constituents dc
          ON dc.symbol = a.symbol AND dc.is_active IS NOT FALSE
        """
    # all indices — deduplicated at SQL level
    return """
    SELECT DISTINCT a.symbol,
           COALESCE(a.name, a.symbol) AS name,
           COALESCE(a.gics_sector, 'Unknown') AS group_name,
           'All' AS index_name
    FROM public.assets a
    WHERE a.symbol IN (
        SELECT symbol FROM public.sp500_constituents   WHERE is_active IS NOT FALSE
        UNION SELECT symbol FROM public.nasdaq100_constituents WHERE is_active IS NOT FALSE
        UNION SELECT symbol FROM public.dow30_constituents    WHERE is_active IS NOT FALSE
    )
    """


# ---------------------------------------------------------------------------
# Core queries
# ---------------------------------------------------------------------------

def fetch_treemap_data(
    conn: psycopg.Connection,
    index_key: str,
    date_from: dt.date,
    date_to: dt.date,
) -> pd.DataFrame:
    """
    Return one row per symbol with start_close, end_close, return_pct,
    and dollar_volume for the given date range.

    Uses DISTINCT ON for O(n log n) first/last lookups within the range.
    Rows missing price data are dropped.
    """
    universe_sql = build_universe_sql(index_key)

    q = f"""
    WITH universe AS (
        {universe_sql}
    ),
    start_px AS (
        SELECT DISTINCT ON (b.symbol)
            b.symbol,
            b.close AS start_close
        FROM public.daily_bars b
        JOIN universe u ON u.symbol = b.symbol
        WHERE b.ts >= %(ts_from)s AND b.ts < %(ts_to)s
        ORDER BY b.symbol, b.ts ASC
    ),
    end_px AS (
        SELECT DISTINCT ON (b.symbol)
            b.symbol,
            b.close AS end_close,
            b.volume AS end_volume
        FROM public.daily_bars b
        JOIN universe u ON u.symbol = b.symbol
        WHERE b.ts >= %(ts_from)s AND b.ts < %(ts_to)s
        ORDER BY b.symbol, b.ts DESC
    )
    SELECT
        u.index_name,
        u.group_name,
        u.symbol,
        u.name,
        s.start_close,
        e.end_close,
        e.end_volume,
        CASE
            WHEN s.start_close IS NULL OR e.end_close IS NULL OR s.start_close = 0 THEN NULL
            ELSE ((e.end_close - s.start_close) / s.start_close) * 100
        END AS return_pct,
        CASE
            WHEN e.end_close IS NULL OR e.end_volume IS NULL THEN NULL
            ELSE (e.end_close * e.end_volume)
        END AS dollar_volume
    FROM universe u
    LEFT JOIN start_px s ON s.symbol = u.symbol
    LEFT JOIN end_px e ON e.symbol = u.symbol
    """

    # Filter on ts itself (not a date cast of it) so Postgres can use the
    # ts index instead of scanning every bar. Same days as
    # (ts AT TIME ZONE 'UTC')::date BETWEEN date_from AND date_to.
    df = pd.read_sql(q, conn, params=utc_day_bounds(date_from, date_to))

    # Dedup cross-listed symbols in the "all" universe (keep first by index_name sort)
    if index_key == "all":
        df = df.sort_values(["symbol", "index_name"]).drop_duplicates(
            "symbol", keep="first"
        )

    return df.dropna(subset=["return_pct", "dollar_volume"])


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False)
def fetch_index_overlap(db_url: str) -> pd.DataFrame:
    """
    Return one row per active symbol with boolean index-membership flags.

    Columns: symbol, name, sector, in_sp500 (bool), in_nasdaq100 (bool), in_dow30 (bool)

    Cached for CACHE_TTL_SECONDS — constituent membership is stable between daily syncs.
    Zero new columns are needed; the three constituent tables are left-joined.
    """
    q = """
    SELECT
        a.symbol,
        COALESCE(a.name, a.symbol)         AS name,
        COALESCE(a.gics_sector, 'Unknown') AS sector,
        (sp.symbol IS NOT NULL)            AS in_sp500,
        (nd.symbol IS NOT NULL)            AS in_nasdaq100,
        (dw.symbol IS NOT NULL)            AS in_dow30
    FROM public.assets a
    LEFT JOIN public.sp500_constituents sp
        ON a.symbol = sp.symbol AND sp.is_active IS NOT FALSE
    LEFT JOIN public.nasdaq100_constituents nd
        ON a.symbol = nd.symbol AND nd.is_active IS NOT FALSE
    LEFT JOIN public.dow30_constituents dw
        ON a.symbol = dw.symbol AND dw.is_active IS NOT FALSE
    WHERE sp.symbol IS NOT NULL
       OR nd.symbol IS NOT NULL
       OR dw.symbol IS NOT NULL
    ORDER BY a.symbol
    """
    with connect(db_url) as conn:
        return pd.read_sql(q, conn)


# One hour, not CACHE_TTL_SECONDS: the header's "Prices as of" line comes
# from max_day, and should catch up soon after the daily update lands.
@st.cache_data(show_spinner=False, ttl=3600)
def fetch_available_date_bounds(
    db_url: str, index_key: str
) -> tuple[dt.date | None, dt.date | None]:
    """
    Return (min_date, max_date) of the bars in the database.

    `index_key` is kept for the call signature; all three indexes share the
    same trading days, so a plain min/max (two index lookups on ts) answers
    it without joining the constituent tables.
    """
    q = """
    SELECT (min(ts) AT TIME ZONE 'UTC')::date, (max(ts) AT TIME ZONE 'UTC')::date
    FROM public.daily_bars
    """
    with connect(db_url) as conn, conn.cursor() as cur:
        cur.execute(q)
        row = cur.fetchone()
    return (row[0], row[1]) if row else (None, None)


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_previous_trading_day(db_url: str, before: dt.date) -> dt.date | None:
    """
    Latest trading day strictly before `before` (skips weekends/holidays).
    Used by the "24 hours" range so it spans the last two closes.
    """
    q = """
    SELECT (max(ts) AT TIME ZONE 'UTC')::date
    FROM public.daily_bars
    WHERE ts <  (%(d)s::date)::timestamp AT TIME ZONE 'UTC'
      AND ts >= (%(d)s::date - 14)::timestamp AT TIME ZONE 'UTC'
    """
    with connect(db_url) as conn, conn.cursor() as cur:
        cur.execute(q, {"d": before})
        row = cur.fetchone()
    return row[0] if row else None


@st.cache_data(ttl=3600, show_spinner=False, max_entries=200)
def fetch_daily_moves(
    db_url: str, symbol: str, date_from: dt.date, date_to: dt.date,
) -> pd.DataFrame:
    """
    One row per trading day after `date_from` up to `date_to`, newest first:
    date, prev_date, close, change_pct (adjusted close vs the previous
    close, so split days don't show up as fake moves). Days after
    date_from are exactly the moves that make up the range's return.
    """
    q = """
    WITH b AS (
      SELECT ts, close, adj_close,
             LAG(adj_close) OVER (ORDER BY ts) AS prev_adj,
             LAG(ts)        OVER (ORDER BY ts) AS prev_ts
      FROM public.daily_bars
      WHERE symbol = %(symbol)s
        AND ts >= %(ts_from)s - INTERVAL '14 days'
        AND ts <  %(ts_to)s
    )
    SELECT (ts AT TIME ZONE 'UTC')::date      AS date,
           (prev_ts AT TIME ZONE 'UTC')::date AS prev_date,
           close::float8                      AS close,
           ((adj_close - prev_adj) / NULLIF(prev_adj, 0) * 100)::float8 AS change_pct
    FROM b
    WHERE ts >= %(ts_from)s + INTERVAL '1 day' AND prev_adj IS NOT NULL
    ORDER BY ts DESC
    """
    bounds = utc_day_bounds(date_from, date_to)
    with connect(db_url) as conn:
        return pd.read_sql(q, conn, params={"symbol": symbol, **bounds})


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_latest_recap(db_url: str) -> tuple[dt.date, str] | None:
    """
    (trading_day, recap) of the newest market recap, written by the daily
    update (src/ai/recap.py). None if there is none yet or the table
    doesn't exist, so the Heatmap simply skips it.
    """
    q = """
    SELECT trading_day, recap FROM public.market_recaps
    ORDER BY trading_day DESC LIMIT 1
    """
    try:
        with connect(db_url) as conn, conn.cursor() as cur:
            cur.execute(q)
            row = cur.fetchone()
    except psycopg.Error:
        return None
    return (row[0], row[1]) if row else None


# ---------------------------------------------------------------------------
# Session-level LRU cache — treemap data
# ---------------------------------------------------------------------------

def _get_session_cache() -> OrderedDict:
    """Return (or create) the per-session treemap LRU cache from session_state."""
    if "treemap_cache" not in st.session_state:
        st.session_state["treemap_cache"] = OrderedDict()
    return st.session_state["treemap_cache"]


def get_treemap_data_cached(
    db_url: str,
    index_key: str,
    date_from: dt.date,
    date_to: dt.date,
    cache_size: int = 12,
) -> pd.DataFrame:
    """
    Session-level LRU cache wrapping fetch_treemap_data.

    Prevents repeated DB queries when the user toggles filters back and forth.
    Set cache_size=0 to disable caching and always hit the DB.
    """
    key = (db_url, index_key, date_from.isoformat(), date_to.isoformat(), _ttl_bucket())

    if "treemap_cache_hits" not in st.session_state:
        st.session_state["treemap_cache_hits"] = 0
    if "treemap_cache_misses" not in st.session_state:
        st.session_state["treemap_cache_misses"] = 0

    if cache_size <= 0:
        st.session_state["treemap_cache_misses"] += 1
        with connect(db_url) as conn:
            return fetch_treemap_data(conn, index_key, date_from, date_to)

    cache = _get_session_cache()

    if key in cache:
        st.session_state["treemap_cache_hits"] += 1
        cache.move_to_end(key)
        return cache[key]

    st.session_state["treemap_cache_misses"] += 1

    with connect(db_url) as conn:
        df = fetch_treemap_data(conn, index_key, date_from, date_to)

    cache[key] = df
    cache.move_to_end(key)
    while len(cache) > cache_size:
        cache.popitem(last=False)

    return df


# ---------------------------------------------------------------------------
# Session-level LRU cache — OHLCV data
# ---------------------------------------------------------------------------

def _get_ohlcv_cache() -> OrderedDict:
    """Return (or create) the per-session OHLCV LRU cache from session_state."""
    if "ohlcv_cache" not in st.session_state:
        st.session_state["ohlcv_cache"] = OrderedDict()
    return st.session_state["ohlcv_cache"]


def get_ohlcv_cached(
    db_url: str,
    symbol: str,
    date_from: dt.date,
    date_to: dt.date,
    cache_size: int = 20,
) -> pd.DataFrame:
    """Session-level LRU cache wrapping repositories.fetch_ohlcv."""
    key = (symbol, date_from.isoformat(), date_to.isoformat(), _ttl_bucket())
    cache = _get_ohlcv_cache()

    if key in cache:
        cache.move_to_end(key)
        return cache[key]

    with connect(db_url) as conn:
        df = fetch_ohlcv(conn, symbol=symbol, date_from=date_from, date_to=date_to)

    cache[key] = df
    cache.move_to_end(key)
    while len(cache) > cache_size:
        cache.popitem(last=False)

    return df


# ---------------------------------------------------------------------------
# Process-wide cached news fetch — survives page refreshes / new sessions
# within the same Streamlit server process. Critical for staying inside
# Marketaux's 100 req/day budget when the user reloads the dashboard.
#
# Uses @st.cache_data instead of session_state so the cache is shared
# across all browser sessions of the same server.
#
# Hit/miss logging
# ----------------
# @st.cache_data only runs the wrapped function on a miss, which means we
# can't directly observe hits from inside it. We keep a small parallel
# tracking dict here that records the wall-clock timestamp of each
# (symbol, limit) we fetched. A subsequent call within CACHE_TTL_SECONDS
# of that timestamp is logged as a HIT; otherwise we log a MISS and call
# Marketaux. The tracking is age-based (not bucket-based) so it stays in
# step with @st.cache_data's age-based eviction.
# ---------------------------------------------------------------------------

import threading
import time as _time_module

_news_seen: dict[tuple, float] = {}
_news_seen_lock = threading.RLock()


def _news_log(msg: str) -> None:
    """Single-line stderr log with [news] prefix — same convention as
    [ask] and [app] elsewhere."""
    print(
        f"[news] {dt.datetime.now().isoformat(timespec='seconds')} {msg}",
        file=sys.stderr,
        flush=True,
    )


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False, max_entries=50)
def _fetch_news_data(token: str, symbol: str, limit: int) -> list[dict]:
    """
    Process-wide cached news fetch. Streamlit hashes the args and caches the
    return value for CACHE_TTL_SECONDS — every call within that window is
    served from memory without hitting Marketaux. Survives page refreshes.
    """
    client = NewsClient(token=token)
    return client.fetch_news(symbol, limit=limit)


def get_news_cached(
    token: str,
    symbol: str,
    limit: int = 10,
    cache_size: int = 20,  # noqa: ARG001 — kept for API compat
) -> list[dict]:
    """
    Fetch news with process-wide caching (12h TTL, 50-entry LRU).
    Survives page refreshes — repeated reloads of the same symbol do not
    burn Marketaux quota.

    Logs every call as either CACHE HIT or CACHE MISS. Source of truth for
    cache state is `@st.cache_data` on `_fetch_news_data`; the parallel
    tracking dict is just for hit/miss telemetry. Raises NewsClientError
    on API failures (caller renders a warning).
    """
    key = (symbol, limit)
    now = _time_module.time()

    with _news_seen_lock:
        seen_at = _news_seen.get(key)
        # A hit means @st.cache_data still has it: same key, fetched less
        # than CACHE_TTL_SECONDS ago.
        is_hit = seen_at is not None and (now - seen_at) < CACHE_TTL_SECONDS
        if not is_hit:
            _news_seen[key] = now
            # Periodic GC: drop entries older than 2× TTL so the dict
            # doesn't grow unbounded across long-running processes.
            stale = [
                k for k, t in _news_seen.items()
                if (now - t) > (CACHE_TTL_SECONDS * 2)
            ]
            for k in stale:
                _news_seen.pop(k, None)

    if is_hit:
        _news_log(f"CACHE HIT: symbol={symbol} limit={limit}")
    else:
        _news_log(
            f"CACHE MISS: symbol={symbol} limit={limit} → calling Marketaux"
        )

    return _fetch_news_data(token, symbol, limit)



@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner=False, max_entries=200)
def get_day_news_cached(
    token: str, symbol: str, after: dt.datetime, before: dt.datetime,
) -> list[dict]:
    """
    Headlines about `symbol` published between two closes (process-wide
    cache, 12h). Callers fetch only on a click, so browsing never spends
    the Marketaux daily quota by itself.
    """
    a, b = (t.astimezone(dt.timezone.utc) for t in (after, before))
    _news_log(f"DAY FETCH: symbol={symbol} {a:%Y-%m-%d %H:%M} → {b:%Y-%m-%d %H:%M} UTC")
    return NewsClient(token=token).fetch_news_between(symbol, after, before, limit=3)

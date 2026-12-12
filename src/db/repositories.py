"""
Database access layer — all SQL queries for the market data schema.

All public functions accept a psycopg.Connection and return plain Python
objects (lists, dicts, DataFrames).  No business logic lives here.

Key functions:
    upsert_asset(conn, asset_row)           Insert/update a row in public.assets
    upsert_daily_bars(conn, bars)           Bulk upsert OHLCV rows into public.daily_bars
    upsert_nasdaq_constituents(conn, rows)  Upsert NASDAQ-100 membership rows
    upsert_dow_constituents(conn, rows)     Upsert Dow 30 membership rows
    fetch_sp500_symbols(conn)               Active S&P 500 tickers
    fetch_nasdaq100_symbols(conn)           Active NASDAQ-100 tickers
    fetch_dow30_symbols(conn)               Active Dow 30 tickers
    fetch_ohlcv(conn, symbol, date_from, date_to)  OHLCV DataFrame for a symbol

Usage:
    from src.db.connection import connect
    from src.db import repositories

    with connect(db_url) as conn:
        symbols = repositories.fetch_sp500_symbols(conn)
        repositories.upsert_daily_bars(conn, bars)
"""
from __future__ import annotations

import datetime as dt
from typing import Any

import pandas as pd
import psycopg


ASSET_UPSERT_SQL = """
INSERT INTO public.assets (
  symbol, name, exchange_code, exchange, asset_type, price_currency, last_refreshed, gics_sector, updated_at
)
VALUES (%(symbol)s, %(name)s, %(exchange_code)s, %(exchange)s, %(asset_type)s, %(price_currency)s, %(last_refreshed)s, %(gics_sector)s, now())
ON CONFLICT (symbol)
DO UPDATE SET
  name = EXCLUDED.name,
  exchange_code = EXCLUDED.exchange_code,
  exchange = EXCLUDED.exchange,
  asset_type = EXCLUDED.asset_type,
  price_currency = EXCLUDED.price_currency,
  last_refreshed = EXCLUDED.last_refreshed,
  gics_sector = COALESCE(EXCLUDED.gics_sector, public.assets.gics_sector),
  updated_at = now();
"""

BAR_UPSERT_SQL = """
INSERT INTO public.daily_bars (
  symbol, ts,
  open, high, low, close, volume,
  adj_open, adj_high, adj_low, adj_close, adj_volume,
  split_factor, dividend
)
VALUES (
  %(symbol)s, %(ts)s,
  %(open)s, %(high)s, %(low)s, %(close)s, %(volume)s,
  %(adj_open)s, %(adj_high)s, %(adj_low)s, %(adj_close)s, %(adj_volume)s,
  %(split_factor)s, %(dividend)s
)
ON CONFLICT (symbol, ts)
DO UPDATE SET
  open = EXCLUDED.open,
  high = EXCLUDED.high,
  low = EXCLUDED.low,
  close = EXCLUDED.close,
  volume = EXCLUDED.volume,
  adj_open = EXCLUDED.adj_open,
  adj_high = EXCLUDED.adj_high,
  adj_low = EXCLUDED.adj_low,
  adj_close = EXCLUDED.adj_close,
  adj_volume = EXCLUDED.adj_volume,
  split_factor = EXCLUDED.split_factor,
  dividend = EXCLUDED.dividend
WHERE
  public.daily_bars.open IS DISTINCT FROM EXCLUDED.open OR
  public.daily_bars.high IS DISTINCT FROM EXCLUDED.high OR
  public.daily_bars.low IS DISTINCT FROM EXCLUDED.low OR
  public.daily_bars.close IS DISTINCT FROM EXCLUDED.close OR
  public.daily_bars.volume IS DISTINCT FROM EXCLUDED.volume OR
  public.daily_bars.adj_open IS DISTINCT FROM EXCLUDED.adj_open OR
  public.daily_bars.adj_high IS DISTINCT FROM EXCLUDED.adj_high OR
  public.daily_bars.adj_low IS DISTINCT FROM EXCLUDED.adj_low OR
  public.daily_bars.adj_close IS DISTINCT FROM EXCLUDED.adj_close OR
  public.daily_bars.adj_volume IS DISTINCT FROM EXCLUDED.adj_volume OR
  public.daily_bars.split_factor IS DISTINCT FROM EXCLUDED.split_factor OR
  public.daily_bars.dividend IS DISTINCT FROM EXCLUDED.dividend;
"""


def fetch_sp500_symbols(conn: psycopg.Connection) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol FROM public.sp500_constituents "
            "WHERE is_active IS NOT FALSE ORDER BY symbol;"
        )
        return [r[0] for r in cur.fetchall()]


def fetch_nasdaq100_symbols(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol FROM public.nasdaq100_constituents "
            "WHERE is_active IS NOT FALSE ORDER BY symbol;"
        )
        return [r[0] for r in cur.fetchall()]


def fetch_dow30_symbols(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol FROM public.dow30_constituents "
            "WHERE is_active IS NOT FALSE ORDER BY symbol;"
        )
        return [r[0] for r in cur.fetchall()]


# One row per trading day after ts_from up to ts_to, newest first: date,
# prev_date, close, change_pct (adjusted close vs the previous close, so a
# split day doesn't show up as a fake move). Params: symbol, ts_from, ts_to
# (see src.marketdata.trading_days.utc_day_bounds). The 14-day lookback
# finds the close before the first day.
DAILY_MOVES_SQL = """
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


def fetch_ohlcv(
    conn: psycopg.Connection,
    symbol: str,
    date_from: dt.date,
    date_to: dt.date,
) -> pd.DataFrame:
    q = """
    SELECT
        (ts AT TIME ZONE 'UTC')::date AS date,
        open, high, low, close, volume
    FROM public.daily_bars
    WHERE symbol = %(symbol)s
      AND ts >= %(ts_from)s AND ts < %(ts_to)s
    ORDER BY ts ASC
    """
    # Same days as (ts AT TIME ZONE 'UTC')::date BETWEEN date_from AND
    # date_to, but filtering on ts itself lets Postgres use the index.
    utc = dt.timezone.utc
    params = {
        "symbol": symbol,
        "ts_from": dt.datetime.combine(date_from, dt.time(), tzinfo=utc),
        "ts_to": dt.datetime.combine(date_to + dt.timedelta(days=1), dt.time(), tzinfo=utc),
    }
    return pd.read_sql(q, conn, params=params)


def upsert_asset(conn: psycopg.Connection, asset_row: dict[str, Any]) -> None:
    with conn.cursor() as cur:
        cur.execute(ASSET_UPSERT_SQL, asset_row)


def upsert_daily_bars(conn: psycopg.Connection, bars: list[dict[str, Any]]) -> None:
    if not bars:
        return
    with conn.cursor() as cur:
        cur.executemany(BAR_UPSERT_SQL, bars)


NASDAQ_UPSERT_SQL = """
INSERT INTO public.nasdaq100_constituents (
  symbol, company, icb_industry, icb_subsector, updated_at
)
VALUES (%(symbol)s, %(company)s, %(icb_industry)s, %(icb_subsector)s, now())
ON CONFLICT (symbol) DO UPDATE SET
  company = EXCLUDED.company,
  icb_industry = EXCLUDED.icb_industry,
  icb_subsector = EXCLUDED.icb_subsector,
  updated_at = now();
"""


def upsert_nasdaq_constituents(
    conn: psycopg.Connection, rows: list[dict[str, Any]]
) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(NASDAQ_UPSERT_SQL, rows)


DOW_UPSERT_SQL = """
INSERT INTO public.dow30_constituents (
  symbol, company, exchange, industry,
  date_added, notes, index_weighting, updated_at
)
VALUES (
  %(symbol)s, %(company)s, %(exchange)s, %(industry)s,
  %(date_added)s, %(notes)s, %(index_weighting)s, now()
)
ON CONFLICT (symbol) DO UPDATE SET
  company = EXCLUDED.company,
  exchange = EXCLUDED.exchange,
  industry = EXCLUDED.industry,
  date_added = EXCLUDED.date_added,
  notes = EXCLUDED.notes,
  index_weighting = EXCLUDED.index_weighting,
  updated_at = now();
"""


def upsert_dow_constituents(conn, rows):
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(DOW_UPSERT_SQL, rows)


# ---------------------------------------------------------------------------
# Ask tab — natural-language query audit log
# ---------------------------------------------------------------------------

def log_nl_query(
    db_url: str,
    *,
    question: str,
    generated_sql: str | None = None,
    status: str,
    error_message: str | None = None,
    row_count: int | None = None,
    duration_ms: int | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    path: str | None = None,                # 'template' | 'ai_sql'
    template_name: str | None = None,       # e.g. 'sector_movers_with_min_return'
    template_params: dict | None = None,    # bound params for replay
    from_cache: bool = False,               # served from in-process LLM cache
    raw_response: str | None = None,        # raw model output (router JSON or SQL block)
    session_id: str | None = None,          # joins to usage_events.session_id
) -> None:
    """
    Insert a row into nl_queries. Best-effort — never raises into the UI.

    Uses the primary db_url (NOT db_url_readonly): the readonly role has no
    INSERT privilege. Connection is short-lived and capped at 3s.
    """
    import json
    template_params_json = (
        json.dumps(template_params, default=str)
        if template_params is not None
        else None
    )
    try:
        with psycopg.connect(db_url, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO nl_queries (
                      question, generated_sql, status, error_message,
                      row_count, duration_ms,
                      input_tokens, output_tokens,
                      cache_read_tokens, cache_creation_tokens,
                      path, template_name, template_params,
                      from_cache, raw_response, session_id
                    ) VALUES (
                      %s, %s, %s, %s,
                      %s, %s,
                      %s, %s,
                      %s, %s,
                      %s, %s, %s::jsonb,
                      %s, %s, %s
                    )
                    """,
                    (
                        question, generated_sql, status, error_message,
                        row_count, duration_ms,
                        input_tokens, output_tokens,
                        cache_read_tokens, cache_creation_tokens,
                        path, template_name, template_params_json,
                        from_cache, raw_response, session_id,
                    ),
                )
            conn.commit()
    except Exception:
        # Audit logging must never break the UI. Log to stderr if needed.
        import sys
        import traceback
        print("WARNING: nl_queries logging failed:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)


# ---------------------------------------------------------------------------
# Usage events — session loads + tab clicks
# ---------------------------------------------------------------------------

# Module-level flag so we only run the CREATE TABLE IF NOT EXISTS DDL once
# per Python process. After the first successful insert the table is known
# to exist and we skip the no-op DDL on every subsequent log call.
_USAGE_EVENTS_ENSURED = False


def _ensure_usage_events_table(conn: psycopg.Connection) -> None:
    """
    Idempotent: create the usage_events table + indices if missing, and add
    the columns a table created before them lacks.
    """
    global _USAGE_EVENTS_ENSURED
    if _USAGE_EVENTS_ENSURED:
        return
    with conn.cursor() as cur:
        # Give up rather than wait behind a long transaction on the table
        # (inserts would queue behind the ALTER); the next event tries again.
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
              id          BIGSERIAL PRIMARY KEY,
              ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
              session_id  TEXT NOT NULL,
              event_type  TEXT NOT NULL,
              from_tab    TEXT,
              to_tab      TEXT,
              user_agent  TEXT,
              is_mobile   BOOLEAN,
              ip          INET,
              source      TEXT
            )
            """
        )
        cur.execute(
            "ALTER TABLE usage_events "
            "ADD COLUMN IF NOT EXISTS ip INET, "
            "ADD COLUMN IF NOT EXISTS source TEXT"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS usage_events_ts_idx ON usage_events (ts DESC)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS usage_events_session_idx ON usage_events (session_id)"
        )
    conn.commit()
    _USAGE_EVENTS_ENSURED = True


def _log_usage_event_sync(
    db_url: str,
    *,
    session_id: str,
    event_type: str,
    from_tab: str | None = None,
    to_tab: str | None = None,
    user_agent: str | None = None,
    is_mobile: bool | None = None,
    ip: str | None = None,
    source: str | None = None,
) -> None:
    """The actual blocking DB write — runs inside the daemon thread."""
    try:
        with psycopg.connect(db_url, connect_timeout=3) as conn:
            _ensure_usage_events_table(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO usage_events (
                      session_id, event_type, from_tab, to_tab,
                      user_agent, is_mobile, ip, source
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        session_id, event_type, from_tab, to_tab,
                        user_agent, is_mobile, ip, source,
                    ),
                )
            conn.commit()
    except Exception:
        import sys
        import traceback
        print("WARNING: usage_events logging failed:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)


def log_usage_event(
    db_url: str,
    *,
    session_id: str,
    event_type: str,                  # 'session_load' | 'tab_change'
    from_tab: str | None = None,
    to_tab: str | None = None,
    user_agent: str | None = None,    # raw User-Agent header
    is_mobile: bool | None = None,    # derived classification
    ip: str | None = None,            # visitor's address (session_load only)
    source: str | None = None,        # ?ref= tag of their link (session_load only)
) -> None:
    """
    Fire-and-forget logger for usage_events. Returns to the caller in
    microseconds — the actual Postgres round-trip happens in a daemon
    thread so a tab-click rerun isn't blocked on cloud DB latency.

    Best-effort: any exception inside the thread is swallowed and logged
    to stderr. Daemon threads die with the process, so an event in flight
    when the process exits is lost — acceptable for low-volume events
    like tab clicks.

    user_agent / is_mobile are captured once per session (server-side via
    st.context.headers) and threaded through every event so an analyst
    can filter the full event stream by device without joining a
    separate session table.

    ip / source (the visitor's address and the ?ref= tag of the link they
    came in on, see src/dashboard/visitors.py) go on the session_load row
    only, so each address is stored once per session; the session's
    other rows join on session_id.
    """
    import threading
    threading.Thread(
        target=_log_usage_event_sync,
        args=(db_url,),
        kwargs={
            "session_id": session_id,
            "event_type": event_type,
            "from_tab": from_tab,
            "to_tab": to_tab,
            "user_agent": user_agent,
            "is_mobile": is_mobile,
            "ip": ip,
            "source": source,
        },
        daemon=True,
    ).start()

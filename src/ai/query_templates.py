"""
Pre-approved parameterized SQL templates for the Ask tab.

Each entry in TEMPLATES is a code-reviewed SELECT/WITH query with a small,
typed parameter surface. The router (src/ai/intent_router.py) chooses one
by name and extracts the parameter values from the user's natural-language
question; this module then validates the params and renders the final SQL
+ bound psycopg params for execute_safe().

Why two parameter surfaces?
    - String / date params are passed through psycopg's named-parameter
      binding (%(name)s) — psycopg handles escaping and SQL injection.
    - Int / float params are inlined into the SQL string at render time
      via str.format(). They are *only* substituted after a strict type
      and range check — the substituted value is therefore guaranteed to
      be a literal Python int/float, which has a safe str() representation.
      We inline numerics because PostgreSQL forbids parameterised LIMIT in
      a way that survives the AST-level validator's LIMIT-rewriting logic,
      and INTERVAL arithmetic is cleanest with literal day counts.

Adding a template:
    1. Append a QueryTemplate to TEMPLATES.
    2. Make sure every {placeholder} is declared as an int/float ParamSpec
       and every %(placeholder)s is declared as a str/date ParamSpec.
    3. Provide 1-3 nl_examples — these are the router's primary signal.
    4. Module import runs _check_template() on every entry; structural
       errors (typos, dangling placeholders, missing params) abort startup.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import expressions as exp


# Whitelisted enum values — used both as router prompt copy and as
# render-time validation guards.

GICS_SECTORS: tuple[str, ...] = (
    "Communication Services",
    "Consumer Discretionary",
    "Consumer Staples",
    "Energy",
    "Financials",
    "Health Care",
    "Industrials",
    "Information Technology",
    "Materials",
    "Real Estate",
    "Utilities",
)

INDEX_KEYS: tuple[str, ...] = ("sp500", "nasdaq100", "dow30", "all")

_TICKER = r"[A-Z][A-Z0-9.\-]{0,9}"
_SYMBOL_PATTERN = rf"^{_TICKER}$"
_SYMBOLS_PATTERN = rf"^{_TICKER}(,{_TICKER}){{0,19}}$"
_SYMBOLS_DESC = (
    "Comma-separated uppercase tickers, no spaces (e.g. \"NVDA,AMD\"). "
    "Magnificent 7 = AAPL,MSFT,GOOGL,AMZN,NVDA,META,TSLA"
)


# ----------------------------------------------------------------------------
# Param specs and template dataclass
# ----------------------------------------------------------------------------

@dataclass(frozen=True)
class ParamSpec:
    type: type                       # str | int | float
    required: bool = True
    default: Any = None
    choices: tuple = ()              # whitelist (e.g. GICS_SECTORS)
    min: Any = None
    max: Any = None
    pattern: str = ""                # regex (str only, e.g. ^[A-Z]{1,5}$)
    description: str = ""            # router prompt copy


@dataclass(frozen=True)
class ChartHint:
    """
    How the Ask AI tab should chart a template's result (see
    src/dashboard/ask_charts.py). kind is "bar", "line" or "none".
    For "line", `series` splits rows into one line per value and
    `y_multi` is plotted instead of `y` when there is more than one series
    (e.g. % change instead of price, so different prices share an axis).
    """
    kind: str
    x: str = ""
    y: str = ""
    series: str = ""
    y_multi: str = ""


@dataclass(frozen=True)
class QueryTemplate:
    name: str
    description: str
    sql: str
    params: dict[str, ParamSpec] = field(default_factory=dict)
    nl_examples: tuple[str, ...] = ()
    chart: ChartHint | None = None   # None = let the tab pick from the columns


class TemplateError(ValueError):
    """Raised by render() when params fail validation or template is unknown."""


# ----------------------------------------------------------------------------
# Reusable SQL fragments
# ----------------------------------------------------------------------------

# Universe filter: which constituents qualify, given an `index` param.
# %(index)s is psycopg-bound — value is one of INDEX_KEYS.
_INDEX_FILTER = """\
(%(index)s = 'all'
 OR (%(index)s = 'sp500'     AND EXISTS (SELECT 1 FROM sp500_constituents     sp WHERE sp.symbol = a.symbol AND sp.is_active IS NOT FALSE))
 OR (%(index)s = 'nasdaq100' AND EXISTS (SELECT 1 FROM nasdaq100_constituents nq WHERE nq.symbol = a.symbol AND nq.is_active IS NOT FALSE))
 OR (%(index)s = 'dow30'     AND EXISTS (SELECT 1 FROM dow30_constituents     d  WHERE d.symbol  = a.symbol AND d.is_active  IS NOT FALSE)))\
"""


# ----------------------------------------------------------------------------
# Template definitions
# ----------------------------------------------------------------------------

_T_SECTOR_MOVERS = QueryTemplate(
    name="sector_movers_with_min_return",
    description=(
        "Stocks in a given GICS sector + index whose adjusted close return "
        "over the last N days exceeds a stated % threshold (gainers only; "
        "use top_movers_by_period for decliners or plain rankings)."
    ),
    params={
        "sector":         ParamSpec(str, choices=GICS_SECTORS,
                                    description="Exact GICS sector name"),
        "index":          ParamSpec(str, choices=INDEX_KEYS,
                                    description="sp500 | nasdaq100 | dow30 | all"),
        "days":           ParamSpec(int, min=1, max=730,
                                    description="Lookback window in calendar days (1-730)"),
        "min_return_pct": ParamSpec(float,
                                    description="Return threshold, e.g. 10 for +10%"),
    },
    sql="""\
WITH universe AS (
  SELECT a.symbol, a.name
  FROM assets a
  WHERE a.gics_sector = %(sector)s AND {index_filter}
),
start_px AS (
  SELECT DISTINCT ON (b.symbol) b.symbol, b.adj_close AS px
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  -- Filter on b.ts directly (not a function over it) so Postgres can
  -- prune by date. Functions like (ts AT TIME ZONE 'UTC')::date disable
  -- that and force a scan of all ten years of bars (~5s vs ~90ms).
  WHERE b.ts >= NOW() - INTERVAL '{days} days'
  ORDER BY b.symbol, b.ts ASC
),
end_px AS (
  SELECT DISTINCT ON (b.symbol) b.symbol, b.adj_close AS px
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  -- 14 days is enough to capture the latest trading day even after
  -- weekends, holidays, and ingest delay, keeping the scan small.
  WHERE b.ts >= NOW() - INTERVAL '14 days'
  ORDER BY b.symbol, b.ts DESC
)
SELECT u.symbol, u.name,
       ROUND(((e.px - s.px) / s.px * 100)::numeric, 2) AS return_pct
FROM universe u
JOIN start_px s ON s.symbol = u.symbol
JOIN end_px   e ON e.symbol = u.symbol
WHERE ((e.px - s.px) / s.px * 100) > {min_return_pct}
ORDER BY return_pct DESC
LIMIT 100""",
    nl_examples=(
        "Which Health Care stocks in the S&P 500 are up more than 10% in the last 30 days?",
        "Energy names in the NASDAQ-100 that gained 5% this quarter",
    ),
)


_T_SYMBOL_AVG_VOLUME = QueryTemplate(
    name="symbol_avg_volume",
    description="Average daily volume for one symbol over the last N days.",
    params={
        "symbol": ParamSpec(str, pattern=_SYMBOL_PATTERN,
                            description="Ticker symbol, uppercase"),
        "days":   ParamSpec(int, min=1, max=3650,
                            description="Lookback window in calendar days (1-3650)"),
    },
    sql="""\
SELECT ROUND(AVG(volume)) AS avg_volume,
       COUNT(*)           AS trading_days
FROM daily_bars
WHERE symbol = replace(%(symbol)s, '.', '-')
  AND ts >= NOW() - INTERVAL '{days} days'
LIMIT 1""",
    nl_examples=(
        "What's the average daily volume for NVDA over the past 90 days?",
        "Average volume of AAPL last 30 days",
    ),
)


_T_TOP_MOVERS = QueryTemplate(
    name="top_movers_by_period",
    description=(
        "Best or worst N stocks by adjusted-close return over the last N "
        "days in the chosen index, optionally within one GICS sector. Use "
        "direction 'worst' for decliners / losers / laggards / fell the most."
    ),
    params={
        "index":     ParamSpec(str, choices=INDEX_KEYS,
                               description="sp500 | nasdaq100 | dow30 | all"),
        "days":      ParamSpec(int, min=1, max=3650,
                               description="Lookback window in calendar days"),
        "top_n":     ParamSpec(int, min=1, max=100,
                               description="Number of rows to return"),
        "direction": ParamSpec(str, required=False, default="best",
                               choices=("best", "worst"),
                               description="best = gainers, worst = decliners"),
        "sector":    ParamSpec(str, required=False, default="any",
                               choices=("any",) + GICS_SECTORS,
                               description="'any' or an exact GICS sector"),
    },
    sql="""\
WITH universe AS (
  SELECT DISTINCT a.symbol, a.name, a.gics_sector
  FROM assets a
  WHERE {index_filter}
    AND (%(sector)s = 'any' OR a.gics_sector = %(sector)s)
),
start_px AS (
  SELECT DISTINCT ON (b.symbol) b.symbol, b.adj_close AS px
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  -- Filter on b.ts directly (not a function over it) so Postgres can
  -- prune by date. Functions like (ts AT TIME ZONE 'UTC')::date disable
  -- that and force a scan of all ten years of bars (~5s vs ~90ms).
  WHERE b.ts >= NOW() - INTERVAL '{days} days'
  ORDER BY b.symbol, b.ts ASC
),
end_px AS (
  SELECT DISTINCT ON (b.symbol) b.symbol, b.adj_close AS px, b.close
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  -- 14 days is enough to capture the latest trading day even after
  -- weekends, holidays, and ingest delay, keeping the scan small.
  WHERE b.ts >= NOW() - INTERVAL '14 days'
  ORDER BY b.symbol, b.ts DESC
)
SELECT u.symbol, u.name, u.gics_sector AS sector,
       ROUND(e.close::numeric, 2) AS last_close,
       ROUND(((e.px - s.px) / s.px * 100)::numeric, 2) AS return_pct
FROM universe u
JOIN start_px s ON s.symbol = u.symbol
JOIN end_px   e ON e.symbol = u.symbol
ORDER BY CASE WHEN %(direction)s = 'worst'
              THEN (e.px - s.px) / s.px
              ELSE (s.px - e.px) / s.px END ASC
LIMIT {top_n}""",
    nl_examples=(
        "Show me the top 10 NASDAQ-100 stocks by return over the past week.",
        "Worst performers in the Dow 30 over 90 days",
        "Which Energy stocks fell the most this week?",
    ),
    chart=ChartHint("bar", x="return_pct", y="symbol"),
)


_T_CROSS_INDEX = QueryTemplate(
    name="cross_index_membership",
    description="Symbols that are constituents of all three indices simultaneously.",
    params={},
    sql="""\
SELECT a.symbol, a.name, a.gics_sector
FROM assets a
JOIN sp500_constituents     sp ON sp.symbol = a.symbol AND sp.is_active IS NOT FALSE
JOIN nasdaq100_constituents nq ON nq.symbol = a.symbol AND nq.is_active IS NOT FALSE
JOIN dow30_constituents     d  ON d.symbol  = a.symbol AND d.is_active  IS NOT FALSE
ORDER BY a.symbol
LIMIT 100""",
    nl_examples=(
        "Which stocks appear in all three indices?",
        "Symbols common to S&P 500, NASDAQ-100 and Dow 30",
    ),
)


_T_SECTOR_COUNT = QueryTemplate(
    name="sector_count_by_index",
    description="Count of active constituents per GICS sector for the chosen index.",
    params={
        "index": ParamSpec(str, choices=INDEX_KEYS,
                           description="sp500 | nasdaq100 | dow30 | all"),
    },
    sql="""\
SELECT a.gics_sector, COUNT(*) AS n
FROM assets a
WHERE a.gics_sector IS NOT NULL AND {index_filter}
GROUP BY a.gics_sector
ORDER BY n DESC
LIMIT 50""",
    nl_examples=(
        "How many stocks are in each sector across the S&P 500?",
        "Sector breakdown for the NASDAQ-100",
    ),
)


_T_VOLUME_SPIKE = QueryTemplate(
    name="volume_spike_detector",
    description=(
        "Symbols whose most recent volume is at least N× their lookback "
        "average daily volume."
    ),
    params={
        "multiplier":     ParamSpec(float, default=3.0, min=1.0, max=100.0,
                                    description="Spike threshold (e.g. 3.0)"),
        "lookback_days":  ParamSpec(int, default=20, min=5, max=90,
                                    description="Average window in days"),
        "top_n":          ParamSpec(int, default=100, min=1, max=100,
                                    description="Maximum rows to return"),
    },
    sql="""\
WITH recent AS (
  SELECT symbol,
         (ts AT TIME ZONE 'UTC')::date AS d,
         volume
  FROM daily_bars
  -- Filter on `ts` directly so Postgres prunes by date. Adding +5 days
  -- to the lookback acts as a buffer for weekends/holidays.
  WHERE ts >= NOW() - INTERVAL '{lookback_days_plus_5} days'
),
ranked AS (
  SELECT symbol, d, volume,
         ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY d DESC) AS rn
  FROM recent
),
today_vol AS (
  SELECT symbol, volume AS today_volume
  FROM ranked
  WHERE rn = 1
),
avg_vol AS (
  SELECT symbol, AVG(volume) AS avg_volume
  FROM ranked
  WHERE rn BETWEEN 2 AND ({lookback_days} + 1)
  GROUP BY symbol
)
SELECT t.symbol, a.name,
       t.today_volume,
       ROUND(av.avg_volume) AS avg_volume,
       ROUND((t.today_volume / NULLIF(av.avg_volume, 0))::numeric, 2) AS volume_multiple
FROM today_vol t
JOIN avg_vol av ON av.symbol = t.symbol
JOIN assets  a  ON a.symbol  = t.symbol
WHERE t.today_volume >= {multiplier} * av.avg_volume
ORDER BY volume_multiple DESC NULLS LAST
LIMIT {top_n}""",
    nl_examples=(
        "Find symbols where today's volume is at least 3x the 20-day average.",
        "Stocks trading at 5x normal volume",
    ),
)


_T_SYMBOLS_PERFORMANCE = QueryTemplate(
    name="symbols_performance",
    description=(
        "Return, latest close, period high/low close and average volume over "
        "the last N days for one or more named tickers (or a named group like "
        "the Magnificent 7). Use for 'how is X doing', 'how have X, Y and Z "
        "done', 'compare X and Y'."
    ),
    params={
        "symbols": ParamSpec(str, pattern=_SYMBOLS_PATTERN, description=_SYMBOLS_DESC),
        "days":    ParamSpec(int, min=1, max=3650,
                             description="Lookback window in calendar days"),
    },
    sql="""\
WITH px AS (
  SELECT symbol, ts, adj_close, close, volume
  FROM daily_bars
  WHERE symbol = ANY(string_to_array(replace(%(symbols)s, '.', '-'), ','))
    AND ts >= NOW() - INTERVAL '{days} days'
),
start_px AS (
  SELECT DISTINCT ON (symbol) symbol, adj_close
  FROM px ORDER BY symbol, ts ASC
),
end_px AS (
  SELECT DISTINCT ON (symbol) symbol, adj_close, close
  FROM px ORDER BY symbol, ts DESC
),
agg AS (
  SELECT symbol, MAX(adj_close) AS hi, MIN(adj_close) AS lo, AVG(volume) AS avg_vol
  FROM px GROUP BY symbol
)
SELECT e.symbol, a.name,
       ROUND(e.close::numeric, 2) AS last_close,
       ROUND(((e.adj_close - s.adj_close) / s.adj_close * 100)::numeric, 2) AS return_pct,
       ROUND(g.hi::numeric, 2) AS period_high_close,
       ROUND(g.lo::numeric, 2) AS period_low_close,
       ROUND(g.avg_vol) AS avg_volume
FROM end_px e
JOIN start_px s ON s.symbol = e.symbol
JOIN agg      g ON g.symbol = e.symbol
JOIN assets   a ON a.symbol = e.symbol
ORDER BY return_pct DESC
LIMIT 20""",
    nl_examples=(
        "How are the Magnificent 7 stocks performing over the past month?",
        "How have CRWV, NBIS and ALAB done over the past 3 months?",
        "How is AAPL doing this year?",
    ),
    chart=ChartHint("bar", x="return_pct", y="symbol"),
)


_T_PRICE_HISTORY = QueryTemplate(
    name="symbol_price_history",
    description=(
        "Daily (weekly beyond ~6 months) closing prices for 1-5 tickers over "
        "the last N days, with % change since the start. Use when the user "
        "wants a chart, trend, history or price path rather than a summary."
    ),
    params={
        "symbols": ParamSpec(str, pattern=rf"^{_TICKER}(,{_TICKER}){{0,4}}$",
                             description="1-5 comma-separated uppercase tickers"),
        "days":    ParamSpec(int, min=5, max=1825,
                             description="Lookback window in calendar days"),
    },
    sql="""\
WITH px AS (
  SELECT symbol, ts, adj_close, close, volume
  FROM daily_bars
  WHERE symbol = ANY(string_to_array(replace(%(symbols)s, '.', '-'), ','))
    AND ts >= NOW() - INTERVAL '{days} days'
    -- Past ~6 months keep one bar a week (Fridays) so five tickers stay
    -- under the 1000-row result cap.
    AND ({days} <= 200 OR EXTRACT(ISODOW FROM (ts AT TIME ZONE 'UTC')) = 5)
),
base AS (
  SELECT DISTINCT ON (symbol) symbol, adj_close AS px0
  FROM px ORDER BY symbol, ts ASC
)
SELECT (p.ts AT TIME ZONE 'UTC')::date AS date,
       p.symbol,
       ROUND(p.close::numeric, 2) AS close,
       ROUND(((p.adj_close - b.px0) / b.px0 * 100)::numeric, 2) AS change_pct,
       p.volume
FROM px p
JOIN base b ON b.symbol = p.symbol
ORDER BY p.symbol, p.ts
LIMIT 1000""",
    nl_examples=(
        "Chart TSLA over the past 6 months",
        "Show the price trend of NVDA and AMD this year",
    ),
    chart=ChartHint("line", x="date", y="close", series="symbol", y_multi="change_pct"),
)


_T_52W_RANGE = QueryTemplate(
    name="symbols_52w_range",
    description=(
        "Where one or more tickers trade relative to their 52-week high and "
        "low: latest close, the high/low and their dates, and % from each."
    ),
    params={
        "symbols": ParamSpec(str, pattern=_SYMBOLS_PATTERN, description=_SYMBOLS_DESC),
    },
    sql="""\
WITH yr AS (
  SELECT symbol, ts, adj_close, close, adj_high, adj_low
  FROM daily_bars
  WHERE symbol = ANY(string_to_array(replace(%(symbols)s, '.', '-'), ','))
    AND ts >= NOW() - INTERVAL '365 days'
),
cur AS (
  SELECT DISTINCT ON (symbol) symbol, ts, adj_close, close
  FROM yr ORDER BY symbol, ts DESC
),
hi AS (
  SELECT DISTINCT ON (symbol) symbol, ts, adj_high
  FROM yr WHERE adj_high IS NOT NULL ORDER BY symbol, adj_high DESC, ts DESC
),
lo AS (
  SELECT DISTINCT ON (symbol) symbol, ts, adj_low
  FROM yr WHERE adj_low IS NOT NULL ORDER BY symbol, adj_low ASC, ts DESC
)
SELECT c.symbol, a.name,
       ROUND(c.close::numeric, 2) AS last_close,
       ROUND(h.adj_high::numeric, 2) AS high_52w,
       (h.ts AT TIME ZONE 'UTC')::date AS high_date,
       ROUND(((c.adj_close - h.adj_high) / h.adj_high * 100)::numeric, 2) AS pct_from_high,
       ROUND(l.adj_low::numeric, 2) AS low_52w,
       (l.ts AT TIME ZONE 'UTC')::date AS low_date,
       ROUND(((c.adj_close - l.adj_low) / l.adj_low * 100)::numeric, 2) AS pct_from_low
FROM cur c
JOIN hi h ON h.symbol = c.symbol
JOIN lo l ON l.symbol = c.symbol
JOIN assets a ON a.symbol = c.symbol
ORDER BY pct_from_high DESC
LIMIT 20""",
    nl_examples=(
        "How far is NVDA trading below its 52-week high?",
        "Where are the Magnificent 7 versus their 52-week highs?",
    ),
    chart=ChartHint("bar", x="pct_from_high", y="symbol"),
)


_T_NEW_52W_EXTREMES = QueryTemplate(
    name="new_52w_highs_lows",
    description=(
        "Stocks in the chosen index that set a new 52-week high (or low) in "
        "the last N days, i.e. the recent extreme beat the rest of the year."
    ),
    params={
        "index": ParamSpec(str, choices=INDEX_KEYS,
                           description="sp500 | nasdaq100 | dow30 | all"),
        "kind":  ParamSpec(str, choices=("high", "low"),
                           description="high = new 52-week highs, low = new lows"),
        "days":  ParamSpec(int, required=False, default=7, min=1, max=30,
                           description="How recent, in calendar days (default 7)"),
        "top_n": ParamSpec(int, required=False, default=50, min=1, max=100,
                           description="Maximum rows to return"),
    },
    sql="""\
WITH universe AS (
  SELECT DISTINCT a.symbol, a.name, a.gics_sector
  FROM assets a
  WHERE {index_filter}
),
yr AS (
  SELECT b.symbol, b.ts, b.adj_high, b.adj_low, b.close
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  WHERE b.ts >= NOW() - INTERVAL '365 days'
),
stats AS (
  SELECT symbol,
         MAX(adj_high) FILTER (WHERE ts <  NOW() - INTERVAL '{days} days') AS prior_high,
         MIN(adj_low)  FILTER (WHERE ts <  NOW() - INTERVAL '{days} days') AS prior_low,
         MAX(adj_high) FILTER (WHERE ts >= NOW() - INTERVAL '{days} days') AS recent_high,
         MIN(adj_low)  FILTER (WHERE ts >= NOW() - INTERVAL '{days} days') AS recent_low
  FROM yr
  GROUP BY symbol
),
cur AS (
  SELECT DISTINCT ON (symbol) symbol, close
  FROM yr ORDER BY symbol, ts DESC
)
SELECT u.symbol, u.name, u.gics_sector AS sector,
       ROUND(c.close::numeric, 2) AS last_close,
       ROUND((CASE WHEN %(kind)s = 'high' THEN s.recent_high ELSE s.recent_low END)::numeric, 2)
         AS new_extreme,
       ROUND((CASE WHEN %(kind)s = 'high' THEN s.prior_high ELSE s.prior_low END)::numeric, 2)
         AS previous_extreme
FROM stats s
JOIN universe u ON u.symbol = s.symbol
JOIN cur      c ON c.symbol = s.symbol
WHERE (%(kind)s = 'high' AND s.recent_high > s.prior_high)
   OR (%(kind)s = 'low'  AND s.recent_low  < s.prior_low)
ORDER BY u.symbol
LIMIT {top_n}""",
    nl_examples=(
        "Which S&P 500 stocks hit a new 52-week low in the past week?",
        "New 52-week highs in the NASDAQ-100 this week",
    ),
    chart=ChartHint("none"),
)


_T_SECTOR_PERFORMANCE = QueryTemplate(
    name="sector_performance",
    description=(
        "Every GICS sector ranked by average stock return over the last N "
        "days in the chosen index, with median return and gainer/decliner "
        "counts. Use for 'which sectors are doing best/worst'."
    ),
    params={
        "index": ParamSpec(str, choices=INDEX_KEYS,
                           description="sp500 | nasdaq100 | dow30 | all"),
        "days":  ParamSpec(int, min=1, max=3650,
                           description="Lookback window in calendar days"),
    },
    sql="""\
WITH universe AS (
  SELECT DISTINCT a.symbol, a.gics_sector
  FROM assets a
  WHERE a.gics_sector IS NOT NULL AND {index_filter}
),
start_px AS (
  SELECT DISTINCT ON (b.symbol) b.symbol, b.adj_close AS px
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  WHERE b.ts >= NOW() - INTERVAL '{days} days'
  ORDER BY b.symbol, b.ts ASC
),
end_px AS (
  SELECT DISTINCT ON (b.symbol) b.symbol, b.adj_close AS px
  FROM daily_bars b
  JOIN universe u ON u.symbol = b.symbol
  WHERE b.ts >= NOW() - INTERVAL '14 days'
  ORDER BY b.symbol, b.ts DESC
),
rets AS (
  SELECT u.gics_sector AS sector, (e.px - s.px) / s.px * 100 AS r
  FROM universe u
  JOIN start_px s ON s.symbol = u.symbol
  JOIN end_px   e ON e.symbol = u.symbol
)
SELECT sector,
       COUNT(*) AS stocks,
       ROUND(AVG(r)::numeric, 2) AS avg_return_pct,
       ROUND((PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY r))::numeric, 2) AS median_return_pct,
       COUNT(*) FILTER (WHERE r > 0) AS gainers,
       COUNT(*) FILTER (WHERE r < 0) AS decliners
FROM rets
GROUP BY sector
ORDER BY avg_return_pct DESC
LIMIT 20""",
    nl_examples=(
        "Which sectors are holding up best over the past month?",
        "Worst performing sectors in the S&P 500 this year",
    ),
    chart=ChartHint("bar", x="avg_return_pct", y="sector"),
)


TEMPLATES: dict[str, QueryTemplate] = {
    t.name: t
    for t in (
        _T_SECTOR_MOVERS,
        _T_SYMBOL_AVG_VOLUME,
        _T_TOP_MOVERS,
        _T_CROSS_INDEX,
        _T_SECTOR_COUNT,
        _T_VOLUME_SPIKE,
        _T_SYMBOLS_PERFORMANCE,
        _T_PRICE_HISTORY,
        _T_52W_RANGE,
        _T_NEW_52W_EXTREMES,
        _T_SECTOR_PERFORMANCE,
    )
}


# ----------------------------------------------------------------------------
# Render — validate params, return executable SQL + bound params
# ----------------------------------------------------------------------------

# Special inline-substitution keys that aren't first-class params but are
# derived from them. Currently just _lookback_days_plus_5_ used by the
# volume_spike_detector to size the recent-rows window.
_SPECIAL_INLINE = {
    "volume_spike_detector": (
        lambda p: {"lookback_days_plus_5": int(p["lookback_days"]) + 5}
    ),
}


def _check_value(name: str, spec: ParamSpec, value: Any) -> Any:
    """Validate a single param value against its spec; return the coerced value."""
    if value is None:
        if spec.required and spec.default is None:
            raise TemplateError(f"missing required param: {name}")
        if spec.default is not None:
            value = spec.default
        else:
            return None

    # Type coerce: accept ints into float specs and numeric strings into int specs.
    if spec.type is int:
        try:
            value = int(value)
        except (TypeError, ValueError) as e:
            raise TemplateError(f"{name}: expected int, got {value!r}") from e
    elif spec.type is float:
        try:
            value = float(value)
        except (TypeError, ValueError) as e:
            raise TemplateError(f"{name}: expected float, got {value!r}") from e
    elif spec.type is str:
        if not isinstance(value, str):
            raise TemplateError(f"{name}: expected str, got {type(value).__name__}")

    if spec.choices and value not in spec.choices:
        raise TemplateError(
            f"{name}: {value!r} not in allowed choices "
            f"({', '.join(map(repr, spec.choices))})"
        )
    if spec.min is not None and value < spec.min:
        raise TemplateError(f"{name}: {value} below minimum {spec.min}")
    if spec.max is not None and value > spec.max:
        raise TemplateError(f"{name}: {value} above maximum {spec.max}")
    if spec.pattern and not re.fullmatch(spec.pattern, value):
        raise TemplateError(
            f"{name}: {value!r} does not match pattern {spec.pattern}"
        )
    return value


def render(template_name: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """
    Validate `params` against the template's spec and produce executable SQL
    plus a dict of psycopg-named bound params.

    Returns (sql, bound_params). Caller passes them straight to execute_safe().

    Raises TemplateError for:
      - unknown template_name
      - missing required params
      - wrong type / out of range / not in choices / pattern mismatch
    """
    if template_name not in TEMPLATES:
        raise TemplateError(f"unknown template: {template_name}")
    template = TEMPLATES[template_name]

    coerced: dict[str, Any] = {}
    for name, spec in template.params.items():
        coerced[name] = _check_value(name, spec, params.get(name))

    # Numeric (int/float) params are inlined via .format(); strings are bound.
    inline: dict[str, Any] = {}
    bound: dict[str, Any] = {}
    for name, spec in template.params.items():
        v = coerced[name]
        if spec.type in (int, float):
            inline[name] = v
        else:
            bound[name] = v

    # Add the index_filter fragment when the template uses it.
    if "{index_filter}" in template.sql:
        inline["index_filter"] = _INDEX_FILTER

    # Per-template derived inline values.
    if template_name in _SPECIAL_INLINE:
        inline.update(_SPECIAL_INLINE[template_name](coerced))

    sql = template.sql.format(**inline)
    return sql, bound


# ----------------------------------------------------------------------------
# Module-import-time check — every template must parse as a single SELECT/WITH
# ----------------------------------------------------------------------------

_PLACEHOLDER_INT_RE = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")
_PLACEHOLDER_NAMED_RE = re.compile(r"%\(([a-zA-Z_][a-zA-Z0-9_]*)\)s")


def _check_template(t: QueryTemplate) -> None:
    """
    Substitute every placeholder with a safe dummy value and parse the result
    with sqlglot to make sure the SQL is syntactically valid and rooted in
    a SELECT/WITH/UNION/INTERSECT/EXCEPT.

    Run once per template at module import. Any failure raises immediately,
    aborting application startup with a descriptive error.
    """
    sql = t.sql
    # Replace named %(x)s placeholders (strings/dates) with a quoted dummy
    sql = _PLACEHOLDER_NAMED_RE.sub("'__placeholder__'", sql)
    # Replace {x} format placeholders (ints/floats/fragments) with a literal 0
    # — but for index_filter we substitute a benign predicate instead.
    sql = sql.replace("{index_filter}", "(TRUE)")
    sql = _PLACEHOLDER_INT_RE.sub("0", sql)

    try:
        parsed = sqlglot.parse_one(sql, dialect="postgres")
    except Exception as e:
        raise RuntimeError(
            f"template {t.name!r}: SQL fails to parse — {e}\n--- rendered ---\n{sql}"
        ) from e
    allowed = (exp.Select, exp.With, exp.Union, exp.Intersect, exp.Except)
    if not isinstance(parsed, allowed):
        raise RuntimeError(
            f"template {t.name!r}: root node must be SELECT/WITH/UNION/INTERSECT/"
            f"EXCEPT, got {type(parsed).__name__}"
        )

    # Verify every {placeholder} in the SQL is either a declared param or a
    # known special inline key. Catches typos.
    declared = set(t.params) | {"index_filter"}
    if t.name in _SPECIAL_INLINE:
        declared |= set(_SPECIAL_INLINE[t.name]({k: 1 for k in t.params}).keys())
    for ph in _PLACEHOLDER_INT_RE.findall(t.sql):
        key = ph[1:-1]
        if key not in declared:
            raise RuntimeError(
                f"template {t.name!r}: undeclared {{{key}}} placeholder"
            )

    # And every %(name)s placeholder must map to a declared str param.
    for name in _PLACEHOLDER_NAMED_RE.findall(t.sql):
        if name not in t.params:
            raise RuntimeError(
                f"template {t.name!r}: undeclared %({name})s placeholder"
            )
        if t.params[name].type is not str:
            raise RuntimeError(
                f"template {t.name!r}: %({name})s is bound but spec.type is "
                f"{t.params[name].type.__name__} — only str/date params should "
                "be psycopg-bound. Use {{{name}}} for numeric params."
            )


for _t in TEMPLATES.values():
    _check_template(_t)

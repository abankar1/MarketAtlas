"""
Data tools for the research agents: an in-process MCP server named "market".

Every tool reads through the read-only database role (execute_safe) and
returns compact text for the model. Each call is also recorded on the
ResearchContext, so the Ask AI tab can show the same numbers as tables,
charts and headline cards next to the answer.

    daily_moves(symbol, start, end)    one stock's close-to-close moves
    market_context(date, symbol?)      the day's market, index and sector
                                       moves; the stock's move, volume and
                                       rank; the stored daily recap
    company_headlines(symbol, date)    Marketaux headlines between two closes
                                       (only when a Marketaux key is set)
    query_market_data(question)        the everyday Ask AI chain: template or
                                       generated SQL (only with a query model)

The functions at module level have no Agent SDK dependency, so they can be
tested and reused on their own; build_server() imports the SDK.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import re
import statistics
import threading
from dataclasses import dataclass, field
from typing import Any

from src.ai.cache import TTLCache
from src.ai.recap import FACTS_AS_OF_SQL, as_of_params, summarize_rows
from src.db.readonly import execute_safe, validate_sql
from src.db.repositories import DAILY_MOVES_SQL
from src.marketdata.trading_days import ET, close_time, utc_day_bounds

MAX_HEADLINE_REQUESTS = 4        # Marketaux requests per research question
MAX_RANGE_DAYS = 400             # calendar days per daily_moves call
EARLIEST_DAY = dt.date(2010, 1, 1)
FULL_TABLE_DAYS = 45             # longer ranges list only the largest moves
LARGEST_MOVES_SHOWN = 15
QUERY_ROWS_SHOWN = 50

# Headlines for a (symbol, day) don't change once the day is over; a repeat
# question within 12 hours costs no Marketaux request.
_HEADLINE_CACHE = TTLCache(max_entries=300, ttl_seconds=12 * 3600)

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{0,6}(?:-[A-Z]{1,2})?$")
_INDEX_LABELS = ("S&P 500", "NASDAQ-100", "Dow 30")

# The trading day on or before day_end's date, and the one before it.
_TWO_TRADING_DAYS_SQL = """
SELECT (ts AT TIME ZONE 'UTC')::date
FROM public.daily_bars
WHERE symbol = %(symbol)s
  AND ts <  %(day_end)s
  AND ts >= %(day_end)s - INTERVAL '20 days'
ORDER BY ts DESC
LIMIT 2
"""

_RECAP_SQL = "SELECT recap FROM public.market_recaps WHERE trading_day = %(day)s"

_LATEST_CLOSE_SQL = """
SELECT (max(ts) AT TIME ZONE 'UTC')::date
FROM public.daily_bars
WHERE ts >= NOW() - INTERVAL '30 days'
"""


class ToolInputError(ValueError):
    """Bad tool input or an unavailable tool; the message goes to the model."""


@dataclass
class ToolRecord:
    """One tool call, kept for the answer's tables, charts and trail."""
    tool: str
    args: dict
    kind: str          # moves | context | headlines | query | error
    title: str
    data: Any = None


@dataclass
class ResearchContext:
    db_url_readonly: str
    marketaux_token: str = ""
    query_client: Any = None          # AIClient for query_market_data
    today: dt.date = field(default_factory=dt.date.today)
    records: list[ToolRecord] = field(default_factory=list)
    headline_requests: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, rec: ToolRecord) -> None:
        with self._lock:
            self.records.append(rec)

    def take_headline_request(self) -> bool:
        """Count one Marketaux request; False once the per-question cap is hit."""
        with self._lock:
            if self.headline_requests >= MAX_HEADLINE_REQUESTS:
                return False
            self.headline_requests += 1
            return True


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def parse_symbol(raw: Any) -> str:
    """'brk.b' -> 'BRK-B'. Raises ToolInputError for anything else."""
    s = str(raw or "").strip().upper().lstrip("$").replace(".", "-")
    if not _SYMBOL_RE.match(s):
        raise ToolInputError(f"'{raw}' is not a ticker symbol like NVDA or BRK-B.")
    return s


def parse_day(raw: Any, *, name: str = "date", today: dt.date | None = None) -> dt.date:
    today = today or dt.date.today()
    try:
        d = dt.date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        raise ToolInputError(f"{name} must be a date like 2026-12-03, got '{raw}'.") from None
    if d < EARLIEST_DAY or d > today:
        raise ToolInputError(f"{name} {d} is outside the data ({EARLIEST_DAY} to {today}).")
    return d


# ---------------------------------------------------------------------------
# Formatting (pure)
# ---------------------------------------------------------------------------

def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.1f}%"


def pts(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.1f} pts"


def _day(d: Any) -> str:
    """2026-12-03 -> 'Thu 2026-12-03'."""
    if isinstance(d, str):
        d = dt.date.fromisoformat(d)
    return f"{d:%a} {d.isoformat()}"


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def format_moves(symbol: str, start: dt.date, end: dt.date, rows: list[dict]) -> str:
    """rows: newest first, keys date / close / change_pct (DAILY_MOVES_SQL)."""
    rows = [r for r in rows if r.get("change_pct") is not None]
    if not rows:
        return (
            f"No price data for {symbol} from {start} to {end}. It may not be a "
            "member of the S&P 500, NASDAQ-100 or Dow 30, or the market was closed."
        )
    chron = list(reversed(rows))
    growth = 1.0
    for r in chron:
        growth *= 1 + r["change_pct"] / 100
    first, last = chron[0], chron[-1]
    up = max(chron, key=lambda r: r["change_pct"])
    down = min(chron, key=lambda r: r["change_pct"])
    # Two returns, each with both closes named, so a start price is never
    # paired with the wrong percentage.
    prev_close = first["close"] / (1 + first["change_pct"] / 100)
    lines = [
        f"{symbol} close-to-close moves (split-adjusted), {_day(first['date'])} "
        f"to {_day(last['date'])}: {len(chron)} trading days.",
        f"Including {_day(first['date'])}'s own move: from the previous close "
        f"(${prev_close:.2f}) to the {last['date']} close (${last['close']:.2f}), "
        f"{pct((growth - 1) * 100)}.",
    ]
    if len(chron) > 1:
        lines.append(
            f"From the {first['date']} close (${first['close']:.2f}) to the "
            f"{last['date']} close: {pct((last['close'] / first['close'] - 1) * 100)}."
        )
    lines += [
        f"Biggest up day: {_day(up['date'])} {pct(up['change_pct'])}. "
        f"Biggest down day: {_day(down['date'])} {pct(down['change_pct'])}.",
    ]
    if len(chron) <= FULL_TABLE_DAYS:
        lines.append("date | close | change")
        lines += [f"{_day(r['date'])} | ${r['close']:.2f} | {pct(r['change_pct'])}" for r in chron]
    else:
        hi = max(chron, key=lambda r: r["close"])
        lo = min(chron, key=lambda r: r["close"])
        lines.append(
            f"Highest close ${hi['close']:.2f} on {hi['date']}; "
            f"lowest close ${lo['close']:.2f} on {lo['date']}."
        )
        biggest = sorted(chron, key=lambda r: abs(r["change_pct"]), reverse=True)
        biggest = sorted(biggest[:LARGEST_MOVES_SHOWN], key=lambda r: r["date"])
        lines.append(
            f"The {len(biggest)} largest daily moves (ask for a shorter range to see every day):"
        )
        lines += [f"{_day(r['date'])} | ${r['close']:.2f} | {pct(r['change_pct'])}" for r in biggest]
    return "\n".join(lines)


def describe_symbol_day(rows: list[tuple], symbol: str) -> dict | None:
    """
    The stock's row from FACTS_AS_OF_SQL plus where it ranked that day.
    Row layout: d1, d0, symbol, name, sector, sp500, nasdaq100, dow30,
    close, return_pct, volume, avg_volume_20d.
    """
    valid = [r for r in rows if r[9] is not None]
    row = next((r for r in valid if r[2] == symbol), None)
    if row is None:
        return None
    ret = row[9]
    market = [r[9] for r in valid]
    peers = [r for r in valid if row[4] and r[4] == row[4]]
    sector_avg = statistics.fmean(r[9] for r in peers) if peers else None
    if ret >= 0:
        rank = 1 + sum(1 for x in market if x > ret)
        sector_rank = 1 + sum(1 for r in peers if r[9] > ret)
        side = "best"
    else:
        rank = 1 + sum(1 for x in market if x < ret)
        sector_rank = 1 + sum(1 for r in peers if r[9] < ret)
        side = "worst"
    by_ret = sorted(peers, key=lambda r: r[9], reverse=True)
    return {
        "symbol": symbol,
        "name": row[3],
        "sector": row[4],
        "indexes": [label for flag, label in zip(row[5:8], _INDEX_LABELS) if flag],
        "close": float(row[8]),
        "return_pct": float(ret),
        "volume_vs_20d": (float(row[10]) / float(row[11])) if row[10] and row[11] else None,
        "rank": rank,
        "rank_side": side,
        "stocks": len(market),
        "sector_rank": sector_rank if peers else None,
        "sector_stocks": len(peers),
        "sector_avg_pct": sector_avg,
        "market_avg_pct": statistics.fmean(market),
        "sector_leaders": [(r[2], float(r[9])) for r in by_ret[:3]],
        "sector_laggards": [(r[2], float(r[9])) for r in by_ret[::-1][:3]],
    }


def format_context(
    facts: dict, stock: dict | None, symbol: str | None,
    requested: dt.date, recap: str | None,
) -> str:
    td = facts["trading_day"]
    lines = []
    if td != requested.isoformat():
        lines.append(
            f"Note: {requested} has no complete trading day in the data; "
            f"showing {td}, the last one before it."
        )
    idx = facts["avg_stock_return_by_index_pct"]
    lines += [
        f"Market on {_day(td)} (close vs the {facts['previous_day']} close), "
        f"{facts['stocks']} member stocks of the S&P 500, NASDAQ-100 and Dow 30.",
        f"Breadth: {facts['advancers']} up, {facts['decliners']} down. Average stock "
        f"{pct(facts['avg_stock_return_pct'])}, median {pct(facts['median_stock_return_pct'])}.",
        "Average member stock by index (equal-weighted, not the index level): "
        + ", ".join(f"{k} {pct(v)}" for k, v in idx.items()) + ".",
        "Sectors, average stock's move, best to worst: "
        + "; ".join(
            f"{s['sector']} {pct(s['avg_return_pct'])} ({s['stocks']})"
            for s in facts["sectors_best_to_worst"]
        ) + ".",
        "Top gainers: " + ", ".join(
            f"{g['symbol']} {pct(g['return_pct'])}" for g in facts["top_gainers"]) + ".",
        "Top decliners: " + ", ".join(
            f"{g['symbol']} {pct(g['return_pct'])}" for g in facts["top_decliners"]) + ".",
    ]
    if facts["volume_spikes"]:
        lines.append("Volume spikes (volume vs 20-day average): " + ", ".join(
            f"{v['symbol']} {v['volume_vs_20d_avg']}x ({pct(v['return_pct'])})"
            for v in facts["volume_spikes"]) + ".")
    if symbol and stock is None:
        lines.append(
            f"{symbol}: no bar on {td}, or it is not a current member of the three indexes."
        )
    elif stock is not None:
        s = stock
        idx_txt = ", ".join(s["indexes"]) or "no index"
        lines.append(
            f"{s['symbol']} ({s['name']}; {s['sector'] or 'sector unknown'}; {idx_txt}): "
            f"close ${s['close']:.2f}, {pct(s['return_pct'])} on the day."
        )
        if s["volume_vs_20d"] is not None:
            lines.append(f"  Volume: {s['volume_vs_20d']:.1f}x its 20-day average.")
        rank_txt = f"  Rank: {_ordinal(s['rank'])} {s['rank_side']} of {s['stocks']} stocks"
        if s["sector_rank"] is not None:
            rank_txt += (
                f"; {_ordinal(s['sector_rank'])} {s['rank_side']} of "
                f"{s['sector_stocks']} {s['sector']} stocks"
            )
        lines.append(rank_txt + ".")
        if s["sector_avg_pct"] is not None:
            lines.append(
                f"  Stock minus its sector's average: "
                f"{pts(s['return_pct'] - s['sector_avg_pct'])}; sector average "
                f"minus the market average: {pts(s['sector_avg_pct'] - s['market_avg_pct'])}."
            )
            lines.append(
                f"  {s['sector']} leaders: "
                + ", ".join(f"{t} {pct(r)}" for t, r in s["sector_leaders"])
                + "; laggards: "
                + ", ".join(f"{t} {pct(r)}" for t, r in s["sector_laggards"]) + "."
            )
    if recap:
        lines.append(f"Stored daily recap for {td}: {recap}")
    return "\n".join(lines)


def format_headlines(
    symbol: str, prev: dt.date, day: dt.date, articles: list[dict], requested: dt.date,
) -> str:
    lines = []
    if day != requested:
        lines.append(f"Note: {requested} wasn't a trading day for {symbol}; using {day}.")
    window = (
        f"between the {prev} close and the {day} close (4pm New York)"
    )
    if not articles:
        lines.append(f"No Marketaux headlines about {symbol} {window}.")
        return "\n".join(lines)
    lines.append(f"Marketaux headlines about {symbol} published {window}, most relevant first:")
    for i, a in enumerate(articles, 1):
        when = a.get("published_at")
        when_txt = when.astimezone(ET).strftime("%Y-%m-%d %H:%M ET") if when else "time unknown"
        sent = a.get("sentiment")
        sent_txt = f", sentiment {sent:+.2f}" if sent is not None else ""
        desc = (a.get("description") or "").strip()
        if len(desc) > 300:
            desc = desc[:297] + "..."
        lines.append(f"{i}. \"{a.get('title', '').strip()}\" ({a.get('source', '')}, {when_txt}{sent_txt})")
        if desc:
            lines.append(f"   {desc}")
        if a.get("url"):
            lines.append(f"   {a['url']}")
    return "\n".join(lines)


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int,)):
        return str(v)
    if hasattr(v, "__float__"):
        f = float(v)
        return f"{f:.4g}" if abs(f) < 1e6 else f"{f:,.0f}"
    return str(v)


def format_rows(question: str, columns: list[str], rows: list[tuple], how: str) -> str:
    if not rows:
        return f"No rows for: {question} ({how})."
    shown = rows[:QUERY_ROWS_SHOWN]
    lines = [
        f"Result for: {question} ({how}); {len(rows)} rows"
        + (f", first {len(shown)} shown" if len(rows) > len(shown) else "") + ".",
        " | ".join(columns),
    ]
    lines += [" | ".join(_cell(v) for v in r) for r in shown]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool bodies (sync; the SDK handlers run them in a worker thread)
# ---------------------------------------------------------------------------

def run_daily_moves(ctx: ResearchContext, args: dict) -> str:
    sym = parse_symbol(args.get("symbol"))
    start = parse_day(args.get("start"), name="start", today=ctx.today)
    end = parse_day(args.get("end"), name="end", today=ctx.today)
    if end < start:
        raise ToolInputError("end is before start.")
    if (end - start).days > MAX_RANGE_DAYS:
        raise ToolInputError(f"At most {MAX_RANGE_DAYS} days per call; narrow the range.")
    # DAILY_MOVES_SQL returns the days after date_from: step back one day so
    # the move on `start` itself is included.
    params = {"symbol": sym, **utc_day_bounds(start - dt.timedelta(days=1), end)}
    res = execute_safe(ctx.db_url_readonly, DAILY_MOVES_SQL, params, max_rows=1000)
    rows = [dict(zip(res.columns, r)) for r in res.rows]
    ctx.record(ToolRecord(
        "daily_moves", {"symbol": sym, "start": str(start), "end": str(end)},
        "moves", f"{sym} daily moves, {start} to {end}", data=rows,
    ))
    return format_moves(sym, start, end, rows)


def _stored_recap(ctx: ResearchContext, day: str) -> str | None:
    try:
        res = execute_safe(ctx.db_url_readonly, _RECAP_SQL, {"day": day}, max_rows=1)
    except Exception:
        return None  # no table yet, or no privilege: the recap is optional
    return res.rows[0][0] if res.rows else None


def run_market_context(ctx: ResearchContext, args: dict) -> str:
    day = parse_day(args.get("date"), today=ctx.today)
    sym = parse_symbol(args["symbol"]) if args.get("symbol") else None
    res = execute_safe(
        ctx.db_url_readonly, FACTS_AS_OF_SQL, as_of_params(day), max_rows=3000,
    )
    facts = summarize_rows(res.rows)
    if facts is None:
        raise ToolInputError(f"No complete trading day on or before {day}.")
    stock = describe_symbol_day(res.rows, sym) if sym else None
    recap = _stored_recap(ctx, facts["trading_day"])
    title = f"Market on {facts['trading_day']}" + (f" · {sym}" if sym else "")
    ctx.record(ToolRecord(
        "market_context", {"date": str(day), "symbol": sym}, "context", title,
        data={"facts": facts, "stock": stock, "recap": recap},
    ))
    return format_context(facts, stock, sym, day, recap)


def run_company_headlines(ctx: ResearchContext, args: dict) -> str:
    from src.marketdata.news_client import NewsClient

    sym = parse_symbol(args.get("symbol"))
    requested = parse_day(args.get("date"), today=ctx.today)
    if not ctx.marketaux_token:
        raise ToolInputError("Headlines aren't configured; use web search.")
    res = execute_safe(
        ctx.db_url_readonly, _TWO_TRADING_DAYS_SQL,
        {"symbol": sym, **as_of_params(requested)}, max_rows=2,
    )
    days = [r[0] for r in res.rows]
    if len(days) < 2:
        raise ToolInputError(f"No trading data for {sym} on or before {requested}.")
    day, prev = days[0], days[1]
    key = f"{sym}|{day}"
    articles = _HEADLINE_CACHE.get(key)
    if articles is None:
        if not ctx.take_headline_request():
            raise ToolInputError(
                f"Headline limit reached ({MAX_HEADLINE_REQUESTS} requests per "
                "question). Use web search instead."
            )
        articles = NewsClient(token=ctx.marketaux_token).fetch_news_between(
            sym, close_time(prev), close_time(day), limit=3,
        )
        _HEADLINE_CACHE.set(key, articles)
    ctx.record(ToolRecord(
        "company_headlines", {"symbol": sym, "date": str(requested)}, "headlines",
        f"{sym} headlines, {prev} close to {day} close",
        data={"symbol": sym, "day": day, "prev": prev, "articles": articles},
    ))
    return format_headlines(sym, prev, day, articles, requested)


def run_query_market_data(ctx: ResearchContext, args: dict) -> str:
    from src.ai.intent_router import RoutedTemplate, route
    from src.ai.nl_to_sql import CannotAnswerError, generate_sql
    from src.ai.query_templates import render

    question = str(args.get("question") or "").strip()
    if len(question) < 8:
        raise ToolInputError("Ask a full data question, e.g. 'Top 10 NASDAQ-100 decliners over the last 7 days'.")
    if ctx.query_client is None:
        raise ToolInputError("query_market_data isn't available; use the other tools.")
    routed = route(ctx.query_client, question)
    if isinstance(routed, RoutedTemplate):
        sql, params = render(routed.name, routed.params)
        how = f"template {routed.name}"
    else:
        try:
            gen = generate_sql(ctx.query_client, question)
        except CannotAnswerError as e:
            raise ToolInputError(
                f"The stored data can't answer that. {e.detail or e.reason}"
            ) from None
        sql, params, how = validate_sql(gen.sql), None, "generated SQL"
    res = execute_safe(ctx.db_url_readonly, sql, params, max_rows=200)
    ctx.record(ToolRecord(
        "query_market_data", {"question": question}, "query", question,
        data={"columns": res.columns, "rows": res.rows, "how": how},
    ))
    return format_rows(question, res.columns, res.rows, how)


def latest_close_date(db_url_readonly: str) -> dt.date | None:
    """The newest trading day in the data (for the lead's prompt)."""
    res = execute_safe(db_url_readonly, _LATEST_CLOSE_SQL, max_rows=1)
    return res.rows[0][0] if res.rows else None


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

DAILY_MOVES_DESC = (
    "Close-to-close daily moves for one stock (split-adjusted) on every trading "
    "day from start to end inclusive, with the return over those days and the "
    "biggest up and down days. Use it first to find the days the stock actually "
    f"moved. Ranges longer than {FULL_TABLE_DAYS} trading days list only the "
    f"{LARGEST_MOVES_SHOWN} largest moves. At most {MAX_RANGE_DAYS} days."
)
MARKET_CONTEXT_DESC = (
    "What the market did on one trading day: breadth, the average member stock "
    "by index and by sector, top gainers and decliners, volume spikes, and the "
    "stored daily recap. With a symbol, also that stock's move, its volume vs "
    "its 20-day average, its rank in the market and in its sector, and its move "
    "minus its sector's average: this shows whether a move was market-wide, "
    "sector-wide or specific to the stock. A date that isn't a trading day uses "
    "the last trading day before it."
)
HEADLINES_DESC = (
    "Up to 3 news headlines (Marketaux) about one stock published between the "
    "previous trading day's close and the given day's close (4pm New York), "
    f"most relevant first. At most {MAX_HEADLINE_REQUESTS} requests per question, "
    "so use it for the key days only."
)
QUERY_DESC = (
    "Answers a question about the stored daily price, volume, GICS sector and "
    "index-membership data (rankings, returns over a period, 52-week highs and "
    "lows, sector performance) by running a pre-approved or generated SQL query. "
    f"Slower than the other tools; use it only when they don't cover what you "
    f"need. Returns up to {QUERY_ROWS_SHOWN} rows."
)


def tool_names(ctx: ResearchContext) -> list[str]:
    """MCP names of the tools build_server() exposes for this context."""
    names = ["daily_moves", "market_context"]
    if ctx.marketaux_token:
        names.append("company_headlines")
    if ctx.query_client is not None:
        names.append("query_market_data")
    return [f"mcp__market__{n}" for n in names]


def build_server(ctx: ResearchContext):
    """The in-process MCP server ("market") with this question's tools."""
    from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server, tool

    read_only = ToolAnnotations(readOnlyHint=True)

    def handler(name: str, body):
        async def run(args: dict) -> dict:
            try:
                text = await asyncio.to_thread(body, ctx, args)
                return {"content": [{"type": "text", "text": text}]}
            except Exception as e:  # every failure goes back to the model as text
                msg = str(e) if isinstance(e, ToolInputError) else f"{type(e).__name__}: {e}"
                ctx.record(ToolRecord(name, dict(args), "error", msg))
                return {"content": [{"type": "text", "text": f"Error: {msg}"}], "is_error": True}
        return run

    def schema(props: dict, required: list[str]) -> dict:
        return {"type": "object", "properties": props, "required": required}

    symbol = {"type": "string", "description": "Ticker, e.g. NVDA or BRK-B"}
    date = {"type": "string", "description": "Trading day, YYYY-MM-DD"}

    tools = [
        tool("daily_moves", DAILY_MOVES_DESC, schema({
            "symbol": symbol,
            "start": {"type": "string", "description": "First day, YYYY-MM-DD"},
            "end": {"type": "string", "description": "Last day, YYYY-MM-DD"},
        }, ["symbol", "start", "end"]), annotations=read_only)(
            handler("daily_moves", run_daily_moves)),
        tool("market_context", MARKET_CONTEXT_DESC, schema({
            "date": date,
            "symbol": {**symbol, "description": "Optional ticker to place within the day"},
        }, ["date"]), annotations=read_only)(
            handler("market_context", run_market_context)),
    ]
    if ctx.marketaux_token:
        tools.append(tool("company_headlines", HEADLINES_DESC, schema({
            "symbol": symbol, "date": date,
        }, ["symbol", "date"]), annotations=read_only)(
            handler("company_headlines", run_company_headlines)))
    if ctx.query_client is not None:
        tools.append(tool("query_market_data", QUERY_DESC, schema({
            "question": {"type": "string", "description": "A data question in plain English"},
        }, ["question"]), annotations=read_only)(
            handler("query_market_data", run_query_market_data)))
    return create_sdk_mcp_server("market", tools=tools)

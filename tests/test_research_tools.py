"""Tests for src/research/tools.py — input checks, formatting, caps. No DB or network."""
import datetime as dt

import pytest

from src.ai.recap import summarize_rows
from src.db.readonly import ExecutionResult
from src.marketdata.trading_days import close_time
from src.research import tools as T

UTC = dt.timezone.utc
D1, D0 = dt.date(2026, 12, 4), dt.date(2026, 12, 3)
TODAY = dt.date(2026, 12, 5)


def _row(sym, sector, ret, close=100.0, vol=1e6, avg=1e6, sp=True, nd=False, dw=False):
    return (D1, D0, sym, f"{sym} Inc", sector, sp, nd, dw, close, ret, vol, avg)


FACT_ROWS = [
    _row("NVDA", "Information Technology", -7.8, close=138.81, vol=2e6, nd=True, dw=True),
    _row("AMD", "Information Technology", -3.0, nd=True),
    _row("MSFT", "Information Technology", 1.0, nd=True, dw=True),
    _row("XOM", "Energy", 2.0),
    _row("CVX", "Energy", 1.0, dw=True),
]


def _result(columns, rows):
    return ExecutionResult(columns=columns, rows=rows, row_count=len(rows), duration_ms=1, truncated=False)


def _ctx(**kw):
    return T.ResearchContext(db_url_readonly="postgresql://ro", today=TODAY, **kw)


# ---- input parsing ---------------------------------------------------------

@pytest.mark.parametrize("raw,want", [("nvda", "NVDA"), ("brk.b", "BRK-B"), ("$AAPL", "AAPL"), (" BF-B ", "BF-B")])
def test_parse_symbol(raw, want):
    assert T.parse_symbol(raw) == want


@pytest.mark.parametrize("raw", ["", "DROP TABLE", "nvda;--", "TOOLONGSYMBOL", "1ABC"])
def test_parse_symbol_rejects(raw):
    with pytest.raises(T.ToolInputError):
        T.parse_symbol(raw)


def test_parse_day():
    assert T.parse_day("2026-12-04", today=TODAY) == D1
    assert T.parse_day("2026-12-04T15:00:00", today=TODAY) == D1
    for bad in ("2026-12-06", "2009-12-31", "Dec 4", None):
        with pytest.raises(T.ToolInputError):
            T.parse_day(bad, today=TODAY)


# ---- daily_moves -------------------------------------------------------------

def test_daily_moves_includes_start_day_and_compounds(monkeypatch):
    seen = {}

    def fake_exec(db, sql, params=None, max_rows=1000, **kw):
        assert sql is T.DAILY_MOVES_SQL and db == "postgresql://ro"
        seen.update(params)
        return _result(
            ["date", "prev_date", "close", "change_pct"],
            [(D1, D0, 138.81, -7.8), (D0, dt.date(2026, 12, 2), 150.57, -0.8)],
        )

    monkeypatch.setattr(T, "execute_safe", fake_exec)
    ctx = _ctx()
    out = T.run_daily_moves(ctx, {"symbol": "nvda", "start": "2026-12-03", "end": "2026-12-04"})
    assert seen["symbol"] == "NVDA"
    # The SQL returns days after ts_from: one day before start includes start.
    assert seen["ts_from"] == dt.datetime(2026, 12, 2, tzinfo=UTC)
    assert seen["ts_to"] == dt.datetime(2026, 12, 5, tzinfo=UTC)
    assert "2 trading days" in out
    # 0.992 * 0.922 - 1, measured from the close before the start day ...
    assert "from the previous close ($151.78) to the 2026-12-04 close ($138.81), -8.5%" in out
    # ... and from the start day's own close, so neither gets mixed up.
    assert "From the 2026-12-03 close ($150.57) to the 2026-12-04 close: -7.8%" in out
    assert "Biggest down day: Fri 2026-12-04 -7.8%" in out
    assert "Thu 2026-12-03 | $150.57 | -0.8%" in out
    assert ctx.records[-1].kind == "moves" and len(ctx.records[-1].data) == 2


def test_daily_moves_input_errors():
    ctx = _ctx()
    with pytest.raises(T.ToolInputError, match="before start"):
        T.run_daily_moves(ctx, {"symbol": "NVDA", "start": "2026-12-04", "end": "2026-12-01"})
    with pytest.raises(T.ToolInputError, match="narrow"):
        T.run_daily_moves(ctx, {"symbol": "NVDA", "start": "2024-01-01", "end": "2026-12-04"})


def test_format_moves_long_range_lists_largest():
    start = dt.date(2026, 6, 1)
    rows = [
        {"date": start + dt.timedelta(days=i), "close": 100 + i, "change_pct": (i % 7) - 3.0}
        for i in range(80)
    ][::-1]
    out = T.format_moves("AAPL", start, start + dt.timedelta(days=79), rows)
    assert "80 trading days" in out
    assert f"The {T.LARGEST_MOVES_SHOWN} largest daily moves" in out
    assert out.count(" | $") == T.LARGEST_MOVES_SHOWN


def test_format_moves_empty():
    assert "No price data for ZZZ" in T.format_moves("ZZZ", D0, D1, [])


# ---- market_context ------------------------------------------------------------

def test_describe_symbol_day_ranks_against_sector_and_market():
    s = T.describe_symbol_day(FACT_ROWS, "NVDA")
    assert s["rank"] == 1 and s["rank_side"] == "worst" and s["stocks"] == 5
    assert s["sector_rank"] == 1 and s["sector_stocks"] == 3
    assert s["sector_avg_pct"] == pytest.approx((-7.8 - 3.0 + 1.0) / 3)
    assert s["market_avg_pct"] == pytest.approx((-7.8 - 3.0 + 1.0 + 2.0 + 1.0) / 5)
    assert s["volume_vs_20d"] == pytest.approx(2.0)
    assert s["indexes"] == ["S&P 500", "NASDAQ-100", "Dow 30"]
    assert T.describe_symbol_day(FACT_ROWS, "ZZZ") is None
    assert T.describe_symbol_day(FACT_ROWS, "XOM")["rank_side"] == "best"


def test_market_context(monkeypatch):
    def fake_exec(db, sql, params=None, max_rows=1000, **kw):
        if sql is T.FACTS_AS_OF_SQL:
            assert params == {"day_end": dt.datetime(2026, 12, 6, tzinfo=UTC)}
            return _result([], FACT_ROWS)
        assert sql is T._RECAP_SQL and params == {"day": "2026-12-04"}
        return _result(["recap"], [("The average stock fell 0.3%.",)])

    monkeypatch.setattr(T, "execute_safe", fake_exec)
    ctx = _ctx()
    out = T.run_market_context(ctx, {"date": "2026-12-05", "symbol": "nvda"})
    assert "Note: 2026-12-05 has no complete trading day" in out
    assert "Market on Fri 2026-12-04" in out
    assert "Breadth: 3 up, 2 down." in out
    assert "1st worst of 5 stocks; 1st worst of 3 Information Technology stocks" in out
    assert "Stock minus its sector's average: -4.5 pts" in out
    assert "Volume: 2.0x its 20-day average." in out
    assert "Stored daily recap for 2026-12-04: The average stock fell 0.3%." in out
    rec = ctx.records[-1]
    assert rec.kind == "context" and rec.data["stock"]["symbol"] == "NVDA"


def test_format_context_without_symbol_skips_stock_lines():
    facts = summarize_rows(FACT_ROWS)
    out = T.format_context(facts, None, None, D1, None)
    assert "Note:" not in out and "Rank:" not in out
    assert "Sectors, average stock's move, best to worst: Energy +1.5% (2)" in out


# ---- company_headlines -----------------------------------------------------------

@pytest.fixture
def fake_news(monkeypatch):
    T._HEADLINE_CACHE.clear()
    calls = []

    def fake_exec(db, sql, params=None, max_rows=1000, **kw):
        assert sql is T._TWO_TRADING_DAYS_SQL
        return _result(["d"], [(D1,), (D0,)])

    class FakeNewsClient:
        def __init__(self, token):
            assert token == "tok"

        def fetch_news_between(self, symbol, after, before, limit=3):
            calls.append((symbol, after, before))
            return [{
                "title": f"{symbol} beats estimates", "description": "Shares moved.",
                "url": "https://example.com/a", "source": "example.com",
                "published_at": dt.datetime(2026, 12, 4, 14, 30, tzinfo=UTC), "sentiment": 0.4,
            }]

    monkeypatch.setattr(T, "execute_safe", fake_exec)
    monkeypatch.setattr("src.marketdata.news_client.NewsClient", FakeNewsClient)
    yield calls
    T._HEADLINE_CACHE.clear()


def test_headlines_window_and_format(fake_news):
    ctx = _ctx(marketaux_token="tok")
    out = T.run_company_headlines(ctx, {"symbol": "NVDA", "date": "2026-12-04"})
    assert fake_news == [("NVDA", close_time(D0), close_time(D1))]
    assert "between the 2026-12-03 close and the 2026-12-04 close" in out
    assert '1. "NVDA beats estimates" (example.com, 2026-12-04 09:30 ET, sentiment +0.40)' in out
    assert ctx.records[-1].kind == "headlines"


def test_headlines_cap_and_cache(fake_news):
    ctx = _ctx(marketaux_token="tok")
    for sym in ("AAA", "BBB", "CCC", "DDD"):
        T.run_company_headlines(ctx, {"symbol": sym, "date": "2026-12-04"})
    with pytest.raises(T.ToolInputError, match="Headline limit"):
        T.run_company_headlines(ctx, {"symbol": "EEE", "date": "2026-12-04"})
    # A cached (symbol, day) costs no request, even past the cap.
    T.run_company_headlines(ctx, {"symbol": "AAA", "date": "2026-12-04"})
    assert len(fake_news) == T.MAX_HEADLINE_REQUESTS == 4


def test_headlines_need_a_token():
    with pytest.raises(T.ToolInputError, match="web search"):
        T.run_company_headlines(_ctx(), {"symbol": "NVDA", "date": "2026-12-04"})


def test_format_headlines_empty():
    out = T.format_headlines("NVDA", D0, D1, [], requested=D1)
    assert out == "No Marketaux headlines about NVDA between the 2026-12-03 close and the 2026-12-04 close (4pm New York)."


# ---- query_market_data / server ---------------------------------------------------

def test_query_tool_requires_a_client():
    with pytest.raises(T.ToolInputError, match="isn't available"):
        T.run_query_market_data(_ctx(), {"question": "Top 10 NASDAQ-100 decliners this week"})


def test_format_rows_caps_output():
    rows = [(f"S{i}", i * 1.5) for i in range(80)]
    out = T.format_rows("q", ["symbol", "return_pct"], rows, "template x")
    assert f"80 rows, first {T.QUERY_ROWS_SHOWN} shown" in out
    assert len(out.splitlines()) == 2 + T.QUERY_ROWS_SHOWN


def test_tool_names_follow_config():
    assert T.tool_names(_ctx()) == ["mcp__market__daily_moves", "mcp__market__market_context"]
    full = T.tool_names(_ctx(marketaux_token="t", query_client=object()))
    assert full[-2:] == ["mcp__market__company_headlines", "mcp__market__query_market_data"]


def test_build_server():
    pytest.importorskip("claude_agent_sdk")
    server = T.build_server(_ctx(marketaux_token="t"))
    assert server["type"] == "sdk" and server["name"] == "market"

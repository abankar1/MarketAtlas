"""
Market recap: a short AI-written summary of the latest trading day.

Written once per daily update (src/main.py calls run() after prices land)
and stored in public.market_recaps, so every visitor reads the same stored
paragraph and the app makes no AI call per page view.

The numbers come from SQL (compute_facts); the model only turns them into
two or three sentences and is told to use nothing else: no reasons, no
predictions, no advice.

Usage:
    python -m src.ai.recap              # write today's recap if missing
    python -m src.ai.recap --force      # rewrite it
    python -m src.ai.recap --dry-run    # print facts + recap, store nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .client import AIClient

_INDEXES = (("sp500", "S&P 500"), ("nasdaq100", "NASDAQ-100"), ("dow30", "Dow 30"))
_SPIKE_MULTIPLE = 2.5

SYSTEM_PROMPT = """\
You write the daily market recap for Market Atlas, a dashboard covering
S&P 500, NASDAQ-100 and Dow 30 stocks. You get JSON facts about one trading
day's close compared with the previous close.

Write 2-3 sentences, at most 60 words:
1. The overall tone: how many stocks rose vs fell and the average stock's move.
2. The leading and lagging sectors.
3. Two or three standout tickers with their moves; mention a volume spike
   only if it is large.

Rules:
- Use only the numbers in the facts, as given (one decimal).
- After "rose", "fell", "gained", "dropped" and similar verbs write the
  percentage without a sign ("fell 0.3%"); elsewhere use a sign ("+1.2%").
- Index figures are equal-weighted averages of member stocks: write "the
  average S&P 500 stock rose 0.4%", never "the S&P 500 rose 0.4%".
- Refer to stocks by ticker in bold, like **NVDA**.
- Never explain why anything moved (no "amid", "on", "due to"), never
  predict, never give advice.
- No heading, no date, no preamble: just the sentences.
"""

_FACTS_SQL_TEMPLATE = """
WITH days AS (
  -- Recent trading days with a full set of bars (skips a partial day
  -- if an update is still running).
  SELECT ts FROM public.daily_bars
  WHERE {window}
  GROUP BY ts HAVING COUNT(*) >= 100
  ORDER BY ts DESC
  LIMIT 21
),
d AS (
  SELECT (SELECT ts FROM days ORDER BY ts DESC LIMIT 1)          AS d1,
         (SELECT ts FROM days ORDER BY ts DESC OFFSET 1 LIMIT 1) AS d0
),
bars AS (
  SELECT b.symbol, b.ts, b.adj_close, b.close, b.volume
  FROM public.daily_bars b
  WHERE b.ts IN (SELECT ts FROM days)
),
members AS (
  SELECT a.symbol, COALESCE(a.name, a.symbol) AS name, a.gics_sector,
    EXISTS (SELECT 1 FROM public.sp500_constituents s
            WHERE s.symbol = a.symbol AND s.is_active IS NOT FALSE) AS sp500,
    EXISTS (SELECT 1 FROM public.nasdaq100_constituents n
            WHERE n.symbol = a.symbol AND n.is_active IS NOT FALSE) AS nasdaq100,
    EXISTS (SELECT 1 FROM public.dow30_constituents w
            WHERE w.symbol = a.symbol AND w.is_active IS NOT FALSE) AS dow30
  FROM public.assets a
)
SELECT (d.d1 AT TIME ZONE 'UTC')::date, (d.d0 AT TIME ZONE 'UTC')::date,
       m.symbol, m.name, m.gics_sector, m.sp500, m.nasdaq100, m.dow30,
       c1.close::float8,
       ((c1.adj_close - c0.adj_close) / NULLIF(c0.adj_close, 0) * 100)::float8,
       c1.volume::float8,
       (SELECT AVG(v.volume) FROM bars v
        WHERE v.symbol = m.symbol AND v.ts < d.d1)::float8
FROM members m
CROSS JOIN d
JOIN bars c1 ON c1.symbol = m.symbol AND c1.ts = d.d1
JOIN bars c0 ON c0.symbol = m.symbol AND c0.ts = d.d0
WHERE m.sp500 OR m.nasdaq100 OR m.dow30
"""
_FACTS_SQL = _FACTS_SQL_TEMPLATE.format(window="ts >= NOW() - INTERVAL '45 days'")
# The same facts for the last full trading day on or before a given date
# (research tools). Param: day_end, from as_of_params().
FACTS_AS_OF_SQL = _FACTS_SQL_TEMPLATE.format(
    window="ts >= %(day_end)s - INTERVAL '45 days' AND ts < %(day_end)s"
)


def as_of_params(day: dt.date) -> dict[str, dt.datetime]:
    """day_end = midnight UTC after `day`, so that day's bars are included."""
    return {
        "day_end": dt.datetime.combine(
            day + dt.timedelta(days=1), dt.time(), tzinfo=dt.timezone.utc
        )
    }


def _r(x: float) -> float:
    return round(float(x), 2)


def _p(x: float) -> float:
    """Percentages: one decimal is all the recap needs."""
    return round(float(x), 1)


def summarize_rows(rows: list[tuple]) -> dict[str, Any] | None:
    """
    Turn per-stock rows from _FACTS_SQL into the facts the model sees.
    Pure (no DB, no AI) so it can be tested directly.
    """
    rows = [r for r in rows if r[9] is not None]
    if not rows:
        return None
    rets = [r[9] for r in rows]

    def avg(vals: list[float]) -> float | None:
        return _p(statistics.fmean(vals)) if vals else None

    by_index = {
        label: avg([r[9] for r in rows if r[5 + i]])
        for i, (_, label) in enumerate(_INDEXES)
    }
    sectors: dict[str, list[float]] = {}
    for r in rows:
        if r[4]:
            sectors.setdefault(r[4], []).append(r[9])
    sector_list = sorted(
        ({"sector": k, "avg_return_pct": avg(v), "stocks": len(v)} for k, v in sectors.items()),
        key=lambda x: x["avg_return_pct"], reverse=True,
    )

    def stock(r: tuple) -> dict[str, Any]:
        return {"symbol": r[2], "name": r[3], "return_pct": _p(r[9]), "close": _r(r[8])}

    ranked = sorted(rows, key=lambda r: r[9], reverse=True)
    spikes = sorted(
        (r for r in rows if r[11] and r[10] and r[10] >= _SPIKE_MULTIPLE * r[11]),
        key=lambda r: r[10] / r[11], reverse=True,
    )[:5]

    return {
        "trading_day": rows[0][0].isoformat(),
        "previous_day": rows[0][1].isoformat(),
        "stocks": len(rows),
        "advancers": sum(1 for x in rets if x > 0),
        "decliners": sum(1 for x in rets if x < 0),
        "avg_stock_return_pct": avg(rets),
        "median_stock_return_pct": _p(statistics.median(rets)),
        "avg_stock_return_by_index_pct": by_index,
        "sectors_best_to_worst": sector_list,
        "top_gainers": [stock(r) for r in ranked[:5]],
        "top_decliners": [stock(r) for r in ranked[::-1][:5]],
        "volume_spikes": [
            {"symbol": r[2], "volume_vs_20d_avg": round(r[10] / r[11], 1),
             "return_pct": _p(r[9])}
            for r in spikes
        ],
    }


def compute_facts(conn: psycopg.Connection) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(_FACTS_SQL)
        return summarize_rows(cur.fetchall())


def write_recap(client: AIClient, facts: dict[str, Any]) -> tuple[str, int, int]:
    """(recap text, input tokens, output tokens)."""
    resp = client.complete(
        system=SYSTEM_PROMPT,
        user=json.dumps(facts),
        max_tokens=220,
        temperature=0.3,
    )
    text = resp.text.strip().strip('"').strip()
    if not text:
        raise ValueError("empty recap from model")
    return text, resp.input_tokens, resp.output_tokens


def ensure_table(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS public.market_recaps (
              trading_day    DATE PRIMARY KEY,
              recap          TEXT NOT NULL,
              facts          JSONB,
              model          TEXT,
              input_tokens   INTEGER,
              output_tokens  INTEGER,
              created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    conn.commit()


def run(
    conn: psycopg.Connection,
    api_key: str,
    model: str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> str | None:
    """
    Write and store the recap for the latest full trading day. Returns the
    recap, or None when there is nothing to do (already written, no data).
    """
    facts = compute_facts(conn)
    if facts is None:
        print("Recap: no complete trading days found.")
        return None
    day = dt.date.fromisoformat(facts["trading_day"])

    if not dry_run:
        ensure_table(conn)
        if not force:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM public.market_recaps WHERE trading_day = %s", (day,)
                )
                if cur.fetchone():
                    print(f"Recap: {day} already written.")
                    return None

    text, tin, tout = write_recap(AIClient(api_key=api_key, model=model), facts)
    if dry_run:
        print(json.dumps(facts, indent=2))
        return text

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO public.market_recaps
              (trading_day, recap, facts, model, input_tokens, output_tokens)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (trading_day) DO UPDATE SET
              recap = EXCLUDED.recap, facts = EXCLUDED.facts,
              model = EXCLUDED.model, input_tokens = EXCLUDED.input_tokens,
              output_tokens = EXCLUDED.output_tokens, created_at = now()
            """,
            (day, text, Jsonb(facts), model, tin, tout),
        )
    conn.commit()
    print(f"Recap: wrote {day} ({tin} in / {tout} out tokens).")
    return text


def main() -> None:
    from src.config.settings import load_settings
    from src.db.connection import connect

    parser = argparse.ArgumentParser(description="Write the daily market recap")
    parser.add_argument("--force", action="store_true", help="rewrite an existing recap")
    parser.add_argument("--dry-run", action="store_true", help="print, don't store")
    args = parser.parse_args()

    settings = load_settings()
    if not settings.anthropic_api_key:
        raise SystemExit("anthropic_api_key is not configured")
    with connect(settings.db_url) as conn:
        text = run(
            conn, settings.anthropic_api_key, settings.anthropic_model,
            force=args.force, dry_run=args.dry_run,
        )
    if text:
        print(text)


if __name__ == "__main__":
    main()

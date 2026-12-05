"""
Draft new Ask AI templates from the question log, for a person to review.

Reads public.nl_queries for questions that were not answered by a template
(answered by AI-written SQL, refused, or failed), optionally re-routes them
through the current router to drop the ones today's templates already
cover, and asks Claude to group the rest and draft QueryTemplate code.

Nothing is applied automatically: the output is a Markdown file to read,
and any template worth keeping is copied into query_templates.py by hand
(then bump PROMPT_VERSION in cache.py and add a test case).

Usage:
    python -m src.ai.suggest_templates                  # last 90 days
    python -m src.ai.suggest_templates --days 30
    python -m src.ai.suggest_templates --no-reroute     # skip the router pass
    python -m src.ai.suggest_templates --model <model id> --out path.md
"""
from __future__ import annotations

import argparse
import datetime as dt

import psycopg

from .client import AIClient, AIClientError
from .intent_router import RoutedTemplate, _build_template_catalogue, route
from .nl_to_sql import SCHEMA_DDL, GenerationError

_QUESTIONS_SQL = """
SELECT lower(trim(question))          AS q,
       min(question)                  AS question,
       count(*)                       AS times,
       string_agg(DISTINCT status, ', ') AS statuses,
       (array_agg(generated_sql ORDER BY ts DESC)
          FILTER (WHERE status = 'success' AND generated_sql IS NOT NULL))[1] AS sql
FROM public.nl_queries
WHERE ts >= NOW() - make_interval(days => %(days)s)
  AND (path IS DISTINCT FROM 'template' OR status <> 'success')
GROUP BY 1
ORDER BY times DESC, q
LIMIT 200
"""

SYSTEM_PROMPT = f"""\
You help maintain the pre-approved SQL templates behind the Ask AI tab of
Market Atlas, a PostgreSQL warehouse of daily stock prices for S&P 500,
NASDAQ-100 and Dow 30 constituents.

Database schema:
{SCHEMA_DDL}

Existing templates (do not duplicate these):
{_build_template_catalogue()}

You get user questions that no template answered, with how often each was
asked, the outcome, and (when it worked) the SQL the fallback model wrote.

Write Markdown with two sections:

## Proposed templates
Group questions that one parameterised query could answer. For each group
worth a template (prefer groups asked more than once, or ones a user would
obviously ask again), give:
- the questions it covers,
- a ```python block with a complete QueryTemplate(...) using these rules:
  * ParamSpec(str, choices=...) for enums (sectors, index keys, directions),
    ParamSpec(int/float, min=..., max=...) for numbers,
    ParamSpec(str, pattern=...) for tickers;
  * strings are psycopg-bound as %(name)s, numbers are inlined as {{name}};
  * {{index_filter}} is the standard index filter over `assets a`;
  * filter daily_bars.ts directly (ts >= NOW() - INTERVAL '{{days}} days'),
    never a function of ts in WHERE;
  * a single SELECT/WITH ending in LIMIT;
  * 2-3 nl_examples taken from the real questions;
  * chart=ChartHint("bar", x=<value column>, y=<label column>) for
    rankings, ChartHint("line", ...) for time series, or ChartHint("none").
- one line on why it is worth adding.

The exact shape to follow (params is a dict; ParamSpec's first argument is
the type; only int/float params may be inlined with {{name}}, so a choice
like a sort column must be handled with CASE on a bound %(name)s value):

```python
QueryTemplate(
    name="symbol_avg_volume",
    description="Average daily volume for one symbol over the last N days.",
    params={{
        "symbol": ParamSpec(str, pattern=r"^[A-Z][A-Z0-9.\\-]{{0,9}}$",
                            description="Ticker symbol, uppercase"),
        "days":   ParamSpec(int, min=1, max=3650,
                            description="Lookback window in calendar days"),
    }},
    sql=\"\"\"\\
SELECT ROUND(AVG(volume)) AS avg_volume, COUNT(*) AS trading_days
FROM daily_bars
WHERE symbol = %(symbol)s
  AND ts >= NOW() - INTERVAL '{{days}} days'
LIMIT 1\"\"\",
    nl_examples=("What's the average daily volume for NVDA over the past 90 days?",),
    chart=ChartHint("none"),
)
```
{{index_filter}} is a boolean expression over `assets a`, used inside a
WHERE clause: `WHERE a.gics_sector = %(sector)s AND {{index_filter}}`.
For ChartHint("bar", x=..., y=...), x is the numeric column and y the label.

## Leave to the fallback or out of scope
Questions that are one-offs, already handled well, or need data the
warehouse doesn't have (news, reasons, fundamentals, forecasts), one line
each saying which.

Be conservative: three solid templates beat ten speculative ones.
"""


def fetch_questions(conn: psycopg.Connection, days: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(_QUESTIONS_SQL, {"days": days})
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def still_unrouted(client: AIClient, questions: list[dict]) -> tuple[list[dict], list[tuple[str, str]]]:
    """Split into (still unrouted, [(question, template) now routed])."""
    keep, covered = [], []
    for q in questions:
        try:
            r = route(client, q["question"])
        except (GenerationError, AIClientError):
            keep.append(q)
            continue
        if isinstance(r, RoutedTemplate):
            covered.append((q["question"], r.name))
        else:
            keep.append(q)
    return keep, covered


def _format_questions(questions: list[dict]) -> str:
    out = []
    for q in questions:
        out.append(f"- ({q['times']}x, {q['statuses']}) {q['question']}")
        if q.get("sql"):
            out.append("  Fallback SQL:\n  " + q["sql"].strip().replace("\n", "\n  "))
    return "\n".join(out)


def main() -> None:
    from src.config.settings import load_settings
    from src.db.connection import connect

    parser = argparse.ArgumentParser(description="Draft templates from the question log")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--model", default=None, help="defaults to anthropic_model")
    parser.add_argument("--no-reroute", action="store_true",
                        help="don't drop questions today's templates already cover")
    parser.add_argument("--out", default="template_suggestions.md")
    args = parser.parse_args()

    settings = load_settings()
    if not settings.anthropic_api_key:
        raise SystemExit("anthropic_api_key is not configured")
    router_client = AIClient(settings.anthropic_api_key, settings.anthropic_model)
    writer = AIClient(
        settings.anthropic_api_key, args.model or settings.anthropic_model, timeout=120,
    )

    with connect(settings.db_url) as conn:
        questions = fetch_questions(conn, args.days)
    print(f"{len(questions)} distinct questions without a template answer "
          f"in the last {args.days} days.")

    covered: list[tuple[str, str]] = []
    if questions and not args.no_reroute:
        questions, covered = still_unrouted(router_client, questions)
        print(f"{len(covered)} now route to a template; {len(questions)} still don't.")

    lines = [
        f"# Template suggestions — {dt.date.today().isoformat()}",
        "",
        f"Source: nl_queries, last {args.days} days. Draft only: review before "
        "copying anything into src/ai/query_templates.py.",
        "",
    ]
    if covered:
        lines += ["## Already covered by current templates", ""]
        lines += [f"- {q} → `{name}`" for q, name in covered]
        lines.append("")

    if questions:
        resp = writer.complete(
            system=SYSTEM_PROMPT,
            user="Questions:\n" + _format_questions(questions),
            max_tokens=6000,
            temperature=0.2,
        )
        lines.append(resp.text.strip())
        print(f"Drafted with {writer.model} "
              f"({resp.input_tokens} in / {resp.output_tokens} out tokens).")
    else:
        lines.append("Nothing left to suggest.")

    with open(args.out, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()

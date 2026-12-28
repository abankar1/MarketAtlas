---
type: Guide
title: Market Atlas developer guide
description: Configuration, database setup, the data jobs, how Ask AI and local research mode work, the command line tools and the project layout.
resource: ../src
tags: [market-atlas, development, configuration, data-pipeline, ask-ai, research-mode]
timestamp: 2026-12-28T08:09:00Z
audience: developers
---

# Market Atlas developer guide

How to configure, load and run Market Atlas, and how its parts fit
together. For what the app does and how to start it, see
[readme.md](../readme.md). For a full reference of every module, table and
constraint, see [AGENTS.md](../AGENTS.md).

---

## Prerequisites

- **Python 3.12+** (the server and GitHub Actions run 3.12; local works on 3.12-3.14)
- **PostgreSQL 14+**
  - Local: e.g. `brew install postgresql@17`
  - Or hosted on [Neon](https://neon.com) (free tier) — see [docs/deployment.md](deployment.md)
  - Table and role SQL: [docs/database-setup.md](database-setup.md)
- A [Marketstack](https://marketstack.com) API access key (`marketdata_token`)
- An [Anthropic](https://console.anthropic.com) API key (`anthropic_api_key`) — required for the Ask AI tab; also used for AI-based GICS sector classification
- *(Optional)* A [Marketaux](https://www.marketaux.com) API key (`marketaux_token`) — enables the News tab (free tier: 100 requests/day)

---

## Setup (First Time)

`./start.sh` creates `.venv` and installs `requirements.txt` (or
`requirements-research.txt` when `research_agents` is on) on its first run,
and again whenever those files change. The only manual step is the config.

### Configure credentials

`src/config/settings.py` reads config from three sources in priority order:

1. **Streamlit secrets** (`.streamlit/secrets.toml`, git-ignored; template in `.streamlit/secrets.toml.example`)
2. **Environment variables** (`DB_URL`, `MARKETDATA_TOKEN`, `ANTHROPIC_API_KEY`, …) — used by the GitHub Actions jobs and the server ([self-hosting.md](self-hosting.md))
3. **`src/config/configuration.json`** — local-dev fallback (git-ignored)

Local-dev setup:

```bash
cp src/config/configuration.json.example src/config/configuration.json
```

Edit `src/config/configuration.json`:

```json
{
  "db_url": "postgresql://user:password@localhost:5432/market_timeseries",
  "db_url_readonly": "postgresql://atlas_reader:password@localhost:5432/market_timeseries",
  "marketdata_token": "YOUR_MARKETSTACK_ACCESS_KEY",
  "days": 1000,
  "api_sleep_seconds": 0.2,
  "anthropic_api_key": "YOUR_ANTHROPIC_API_KEY",
  "anthropic_model": "claude-haiku-4-5",
  "marketaux_token": "YOUR_MARKETAUX_API_KEY (optional — enables News tab)"
}
```

> `src/config/configuration.json` is git-ignored and will never be committed.
>
> For the hosted setup (Neon, GitHub Actions and the server at
> marketatlas.fyi), follow [docs/deployment.md](deployment.md).

---

## Database Setup

Ensure Postgres is running and the required tables exist before running any importers.
[docs/database-setup.md](database-setup.md) has the SQL to create
`assets`, `daily_bars`, the three constituent tables, the `nl_queries` audit
table and the read-only `atlas_reader` role.

---

## Ask AI tab setup (one-time)

The Ask AI tab needs a separate read-only Postgres role plus the `nl_queries`
audit table. For Neon, see [docs/deployment.md](deployment.md)
(Phase 1). For a local Postgres:

```sql
CREATE ROLE atlas_reader LOGIN PASSWORD 'PICK-A-STRONG-PASSWORD';
GRANT CONNECT ON DATABASE market_timeseries TO atlas_reader;
GRANT USAGE  ON SCHEMA public                TO atlas_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public  TO atlas_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT ON TABLES TO atlas_reader;
```

Then in `configuration.json`:

```jsonc
"db_url_readonly": "postgresql://atlas_reader:PASSWORD@localhost:5432/market_timeseries",
"anthropic_api_key": "sk-ant-...",
"anthropic_model": "claude-haiku-4-5"   // optional, this is the default
```

The `nl_queries` audit table and the `usage_events` lifecycle table are
auto-created on first use — no manual DDL required. Each session's first
`usage_events` row also records the visitor's IP (when `client_ip_header`
is set) and the `?ref=` tag of the link they came in on.

How a question gets answered (hybrid template-first flow):

1. **Intent routing** — Claude classifies the question against a small
   library of pre-approved templates in [src/ai/query_templates.py](../src/ai/query_templates.py)
   and emits a JSON intent like `{"template": "sector_count_by_index", "params": {"index": "sp500"}}`.
   Recent conversational turns are folded into the prompt so referential
   follow-ups like "their names" or "what about volume?" resolve correctly.
2. **Template path** — if a template matched, `query_templates.render()`
   validates the params against a typed `ParamSpec` (allowlist for sectors
   / indices, min-max for numerics, regex for symbols), binds string params
   via psycopg, and inlines numeric params after type-checking. The model
   never sees the SQL bodies — its only job is intent classification.
3. **AI-SQL fallback** — if the router decides no template fits, the
   free-form generator runs: Claude writes a `SELECT`, `sqlglot` validates
   it (rejects DML/DDL even inside CTEs and a deny-list of dangerous
   functions), and the result runs on the readonly role.
4. **Narrative summary** — a short Haiku call turns the result rows into a
   1-line answer in plain English. Empty rows ("No rows matched.") and a
   "See the **Stock Detail** tab for the full chart." pointer are handled
   here.
5. **Audit log** — every question is logged to `public.nl_queries` with
   status, row count, duration, token usage, path taken, template name +
   bound params (template path), `from_cache`, and `raw_response`.

Safety notes:
- All SQL — templated or AI-generated — runs only on the `atlas_reader`
  role with `SELECT`-only privileges. `execute_safe()` sets a
  per-connection `statement_timeout=15000ms` and `SET TRANSACTION READ ONLY`.
- Adding a new question shape means appending a new `QueryTemplate` to
  [src/ai/query_templates.py](../src/ai/query_templates.py); the import-time
  self-check parses every template through sqlglot and aborts startup if
  any one is malformed.
- The LLM decision caches (route / ai_sql / narrate) are versioned via
  `PROMPT_VERSION` in [src/ai/cache.py](../src/ai/cache.py) — bumping the
  string invalidates every stale entry on the next deploy.

---

## Local research mode (optional, your machine only)

Two optional settings change how Ask AI answers when you run the dashboard
on your own machine. Leave them out of the config (the default) and the app
behaves exactly as deployed.

`./start.sh` asks for a launch mode and sets these per run, without
editing the config: `recorded` (default: research team on, answered from
recordings), `live` (research team on, billed), `local` (local model, no
research team) or `standard` (as deployed). It passes the mode in
`MARKET_ATLAS_MODE`, which `load_settings()` applies over the config; see
`apply_launch_mode()` in [settings.py](../src/config/settings.py). The
settings below are what the modes switch.

**Everyday questions on a local model.** With `local_model` set, the router,
the generated SQL and the one-line answer run on a model served by
[Ollama](https://ollama.com), with no Anthropic calls:

```bash
ollama pull qwen3.8:27b
```

Ollama starts only when it's needed. `./start.sh` checks that it's installed
and the model is downloaded, but doesn't start it. The first everyday Ask AI
question starts `ollama serve` (`src/ai/local_server.py`), and the dashboard
stops it again when it exits. A server you started yourself is used as is and
left running.

```jsonc
"local_model": "qwen3.8:27b",
"local_model_url": "http://localhost:11434"   // the default
```

If Ollama can't be started (not installed, or `local_model_url` points at
another machine), the tab says why. It never switches to Claude on its own.

**"Why" questions go to a research team.** With `research_agents` on,
questions like "Why did NVDA fall last week?" go to a team of Claude agents
built with the Claude Agent SDK. `./start.sh` installs the extra package
(`requirements-research.txt`) when this is on.

```jsonc
"research_agents": true,
"research_model": "claude-sonnet-5-5",   // the lead agent; "claude-opus-5-5" also works
"research_budget_usd": 1.5,              // hard spending cap per question
"research_daily_limit": 10,              // live research questions per server per day
"research_visitor_limit": 3,             // live research questions per visitor per day
"research_max_concurrent": 2             // live research runs at once
```

The hosted app can turn the research team on too: set
`RESEARCH_AGENTS='true'` in the server's settings file. The **Deep research**
and **Use recorded runs** switches then appear at the top of the Ask AI tab
for every visitor. `research_visitor_limit` caps each visitor's live runs a
day, `research_daily_limit` caps them across all visitors, and
`research_max_concurrent` caps how many run at once. A visitor is an IP
address when `client_ip_header` names the header a proxy sets (Caddy sets
`X-Real-IP` on the server), and otherwise a browser session; see
[self-hosting.md](self-hosting.md).

The research team needs `anthropic_api_key` and `db_url_readonly`.
`marketaux_token` adds a company-headlines tool.

How a research question runs:

1. A lead agent gets the numbers first, through read-only data tools: the
   stock's daily moves, how its sector and the market did that day, its
   volume against its 20-day average, and the stored daily recap.
2. It sends researchers in parallel, with exact dates:
   - one company researcher per stock (earnings, guidance, analyst actions,
     news);
   - for broad moves, a macro researcher (economic data, the Fed, yields,
     oil, sector news).

   They search the web and read the pages they find.
3. A fact-checker re-opens the cited pages and checks dates and numbers
   against the database. If the check doesn't finish, the answer is
   labelled "Not fact-checked".
4. The answer says what happened and why. Each reason has a confidence
   level and dated sources. It also says whether the move was market-wide,
   sector-wide or specific to the stock. It never makes buy/sell calls or
   gives price targets.

A question goes to the team when:
- it asks why something moved;
- the router decides it needs research; or
- the **Deep research** toggle is on.

Everything else stays on the everyday path.

Limits on each research question:
- at most 4 researchers, with at most 4 at a time, plus the fact-checker,
  whose run is always kept for it (a hook refuses anything past that);
- researchers can't start agents of their own;
- every agent has a turn limit;
- spending stops at `research_budget_usd`.

A typical question uses 3 to 6 agents, counting the lead, and takes 1 to 3
minutes. Each run writes a row to `nl_queries` with `path = 'research'`. The
row holds the run's cost, its agent count, and a JSON trail of the searches
and pages behind the answer.

Checks:

```bash
.venv/bin/python -m src.ai.eval_router --research
```

That command measures router accuracy and speed on the local model, at no
cost.

```bash
.venv/bin/python -m src.research.smoke "Why did NVDA fall last week?"
```

That command runs one research question and prints its trail, agent count
and cost. It's billed.

**Record once, replay for free.** A set of FAANG + NVDA research questions
can be recorded live and then replayed without calling Claude, the database
or Marketaux. Replay shows the same progress, answer, data and trail:

```bash
.venv/bin/python -m src.research.suite --record   # billed, about $0.10-0.40 per question
.venv/bin/python -m src.research.suite --replay   # free; writes tests/cassettes/research/REPORT.md
```

In the dashboard, the **Use recorded runs** toggle on the Ask AI tab
(next to **Deep research**) lists the recorded questions as buttons. Click
one to watch the team's run replay at 4x speed: progress, answer, data
and trail, with no Claude calls, no cost and no question limit.
`"research_replay": true` starts with the toggle on, and
`"research_record": true` saves every live research run.

How data moves through all of this, with a system design diagram:
[docs/research-mode.md](research-mode.md).

---

## Data Workflow (Order Matters)

Run these steps once on a fresh database, then only the daily update is needed afterward.

### Step 1 — Sync index constituents

Populate the three index membership tables from live data:

```bash
source .venv/bin/activate
python -m src.sync_constituents
```

This fetches the latest S&P 500, NASDAQ-100, and Dow 30 membership from
the constituent tables on Wikipedia (no API key required), diffs against
the database, and handles additions/removals automatically.

Options:

```bash
python -m src.sync_constituents --dry-run       # show diff without writing
python -m src.sync_constituents --skip-sector   # skip AI sector classification
```

### Step 2 — Backfill historical data (one-time)

Fetch up to 10 years of daily bars for every symbol across all three indices:

```bash
python -m src.backfill.backfill_10y
```

Custom number of years (example: 5 years):

```bash
python -m src.backfill.backfill_10y --years 5
```

### Step 3 — Daily incremental update

Run this each trading day to pull the latest bars:

```bash
python -m src.main
```

This automatically syncs constituents first (skippable with `--skip-sync`),
then fetches only missing price data for all active symbols.

---

## Running the Dashboard

### Locally

```bash
./start.sh
```

It asks for a launch mode (see above), sets up what's missing, starts
Streamlit without a browser, runs the first page once through
[warmup.py](../src/dashboard/warmup.py) so the database is awake and the
shared caches are full, then opens the browser. The warm-up run passes
`?warmup=1`, which the app doesn't log as a visit. Options are listed in
[readme.md](../readme.md#start-it-on-your-computer) and by
`./start.sh --help`.

### Hosted

The hosted setup is documented in [docs/deployment.md](deployment.md):

- **A Linux server** behind Caddy serves the dashboard at marketatlas.fyi from the `release` branch; see [self-hosting.md](self-hosting.md). The server's files are in `deploy/`.
- **Neon** (managed Postgres, free tier) holds the data
- **GitHub Actions** (`.github/workflows/daily-update.yml`) runs `python -m src.main` on a cron schedule (Tue/Thu/Sat 09:17 UTC, which is 1:17am PST / 2:17am PDT, catching up on the days since the last run) so the cloud DB stays current

marketatlas.streamlit.app, where the dashboard used to run, now only redirects to marketatlas.fyi.

Five tabs; all but Ask AI start with a filter row (index + time range; the Heatmap adds a sector filter in front):

- **Heatmap** — a short AI-written recap of the latest trading day (written once by the daily update, stored in `market_recaps`); treemap tiles sized by dollar volume, colored by **percentile rank** of return % within the visible universe (Worst / Median / Best); sector filter; Finviz-style palette; top-5 / bottom-5 movers strip (▲/▼) with price and % / $ change; on phones the tiles show price and % change (no hover on touch screens); sector parents show dollar-volume-weighted return + avg start/end close on hover
- **Ask AI** — natural-language query tab. Type a question in plain English ("Which Health Care stocks in the S&P 500 are up more than 10% in the last 30 days?"). Claude first tries to route the question to one of the pre-approved SQL templates in [src/ai/query_templates.py](../src/ai/query_templates.py); if no template matches, it falls back to free-form `SELECT` generation. Multi-turn memory carries the last few turns so follow-ups like "their names" or "what about volume?" resolve. Answers come with a chart when one helps, suggested follow-up questions, and buttons that open the answer's stocks in Stock Detail. Each visitor can ask 20 questions an hour. Both paths run on a separate read-only Postgres role with a 15-second statement timeout and a 1,000-row cap. Every question is logged to `nl_queries`. Requires `db_url_readonly` and `anthropic_api_key` in config; see the **Ask AI tab setup** section below.
- **Sector Synopsis** — sector breadth bar chart (click to drill in); ranked per-stock bar chart; auto-selects the top-performing sector on load
- **Stock Detail** — full per-stock candlestick with toggleable overlays (SMA 20/50, EMA 20, Bollinger Bands, RSI, MACD, ATR, OBV); index membership badges; Compare mode for normalized multi-symbol performance comparison (up to 5 symbols); defaults to AAPL
- **News** — recent per-symbol headlines from [Marketaux](https://www.marketaux.com) with title, snippet, source, relative timestamp, and sentiment pill (Positive / Neutral / Negative). Symbol selection is shared with Stock Detail. Requires `marketaux_token` in config; otherwise the tab shows a setup notice.

> An **Index Overlap** view exists in the codebase (`src/dashboard/index_overlap.py`) but is currently hidden from the tab strip. Re-enable it by adding `"Index Overlap"` back into `_TABS` in [src/dashboard/app.py](../src/dashboard/app.py).

Filter row (top of every tab except Ask AI):
- Index: All indexes (default) | S&P 500 | NASDAQ-100 | Dow 30
- Time range: 24 hours | 1 week (default) | 1 month | 3 months | 6 months | 1 year | Custom… (calendar for start and end dates)

The dashboard runs on Pacific time (America/Los_Angeles) whatever the server's timezone: "today", the time-range presets, the "Prices as of" line and the Ask AI daily limit all follow it. Market closes are still 4pm New York time.

Developer mode (`STREAMLIT_CLIENT_TOOLBAR_MODE=developer`) adds a sidebar with cache stats and a clear-cache button.

The heatmap always uses the **Finviz-style** palette (dark red → grey → dark green). The other palettes (RdYlGn, RdBu, Viridis) and the ranked-table view are still in [src/dashboard/heatmap.py](../src/dashboard/heatmap.py), just hidden from the UI.

---

## Constituent Sync

Index membership is kept current via the sync service. It pulls data from
the constituent tables on Wikipedia (community-maintained, typically same-day
for additions/deletions, no API key required):

- S&P 500: <https://en.wikipedia.org/wiki/List_of_S%26P_500_companies>
- NASDAQ-100: <https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies>
- Dow 30: <https://en.wikipedia.org/wiki/List_of_Dow_Jones_Industrial_Average_companies>

- **Additions** — new symbols are inserted into the constituent table and a minimal `assets` row is created
- **Removals** — dropped symbols are soft-deleted (`is_active = FALSE`, `removed_date` recorded) so historical data is preserved
- **Sector classification** — new symbols are classified into GICS sectors via the Claude API (if `anthropic_api_key` is configured)

The sync runs automatically at the start of `python -m src.main`. To run it standalone:

```bash
python -m src.sync_constituents
```

---

## Backup

`pg_dump` works for both local Postgres and Neon (use Neon's direct, non-pooled
connection string). Neon also keeps point-in-time restore history; see
[docs/deployment.md](deployment.md) Phase 2 for copying data between databases.

---

## Quick Module Checks

```bash
python -c "from src.marketdata.client import MarketDataClient; print('client ok')"
python -c "from src.db import repositories as db_repositories; print('repos ok')"
```

---

## Debugging

Always use module mode when running src scripts:

```bash
python -m src.main        # correct
python src/main.py        # incorrect — breaks relative imports
```

---

## Database Tables

| Table | Purpose |
|---|---|
| `assets` | Master symbol registry (name, exchange, GICS sector) |
| `daily_bars` | Time-series OHLCV + adjusted prices, splits, dividends |
| `sp500_constituents` | S&P 500 index membership (with `is_active` soft-delete flag) |
| `nasdaq100_constituents` | NASDAQ-100 membership (with `is_active` soft-delete flag) |
| `dow30_constituents` | Dow 30 membership (with `is_active` soft-delete flag) |

---

## Project Structure

```
Market Atlas/
├── src/
│   ├── config/
│   │   ├── configuration.json          # git-ignored (real credentials, local-dev fallback)
│   │   ├── configuration.json.example  # committed (safe placeholder)
│   │   └── settings.py                 # 3-source loader: st.secrets → env vars → JSON file
│   ├── db/
│   │   ├── connection.py
│   │   ├── readonly.py                 # sqlglot validator + readonly executor (Ask AI)
│   │   └── repositories.py             # all SQL — upserts, fetches, nl_queries + usage_events log
│   ├── ai/
│   │   ├── client.py                   # Anthropic Messages API wrapper (httpx)
│   │   ├── local_server.py             # starts Ollama on first use, stops it on exit
│   │   ├── query_templates.py          # pre-approved SQL templates (Ask AI primary path)
│   │   ├── intent_router.py            # Claude call: question → template name + params
│   │   ├── nl_to_sql.py                # free-form NL → SQL fallback
│   │   ├── narrate.py                  # 1-line answer + suggested follow-ups for a SQL result
│   │   ├── recap.py                    # daily market recap (run by src/main.py)
│   │   ├── suggest_templates.py        # draft new templates from the question log, for review
│   │   ├── eval_router.py              # router accuracy + latency on a model (local research mode)
│   │   ├── memory.py                   # ConversationTurn + transcript helpers (multi-turn memory)
│   │   └── cache.py                    # process-wide LRU+TTL caches; PROMPT_VERSION invalidation
│   ├── marketdata/
│   │   ├── client.py                   # Marketstack API client (OHLCV)
│   │   ├── news_client.py              # Marketaux API client (news + sentiment)
│   │   └── trading_days.py             # market close times and holidays, biggest move, UTC day bounds
│   ├── research/                       # local research mode (needs requirements-research.txt)
│   │   ├── tools.py                    # read-only data tools for the agents
│   │   ├── agents.py                   # lead prompt + company / macro / fact-checker agents
│   │   ├── orchestrator.py             # Agent SDK options, limits, run loop; record/replay
│   │   ├── cassettes.py                # recorded runs, saved and loaded as JSON
│   │   ├── suite.py                    # FAANG + NVDA scenarios: record, replay, check
│   │   └── smoke.py                    # run one research question from the command line
│   ├── services/
│   │   ├── constituent_sync.py         # Wikipedia index membership sync
│   │   ├── daily_bar_importer.py       # incremental OHLCV importer
│   │   └── sector_classifier.py        # GICS sector classification (Claude API)
│   ├── dashboard/
│   │   ├── app.py                      # Streamlit entry point — tabs, filter row, lifecycle logging
│   │   ├── data.py                     # DB queries + LRU caches
│   │   ├── charts.py                   # Plotly figure builders
│   │   ├── indicators.py               # SMA, EMA, Bollinger, RSI, MACD, ATR, OBV
│   │   ├── heatmap.py                  # Heatmap tab + top-5 movers strip
│   │   ├── sector_synopsis.py          # Sector Synopsis tab
│   │   ├── stock_detail.py             # Stock Detail tab
│   │   ├── news.py                     # News tab (Marketaux headlines)
│   │   ├── index_overlap.py            # Index Overlap tab (hidden — see _TABS)
│   │   ├── ask.py                      # Ask AI tab (router → template OR AI-SQL fallback)
│   │   ├── ask_research.py             # research answers: progress, sources, trail
│   │   ├── research_limits.py          # Deep research limits: per visitor, per server, at once
│   │   └── ask_charts.py               # chart for an Ask AI answer
│   ├── backfill/
│   │   └── backfill_10y.py
│   ├── main.py                         # Daily update orchestrator
│   └── sync_constituents.py            # Constituent sync entry point
├── docs/
│   ├── development.md                  # this guide
│   ├── research-mode.md                # research mode data flow + diagram
│   ├── architecture/                   # system design diagram (HTML source, PNG, render.py)
│   ├── user-guide.md                   # Dashboard user guide
│   ├── deployment.md                   # Neon + GHA + server runbook, day-2 operations
│   ├── self-hosting.md                 # own server behind Caddy: limits, deploy key, timer deploys
│   └── database-setup.md               # Table + read-only role SQL
├── deploy/                             # self-hosting files: systemd, Caddy, fail2ban, deploy.sh
├── .github/workflows/
│   └── daily-update.yml                # GHA cron: market data refresh (Tue/Thu/Sat 09:17 UTC = 1:17am PST / 2:17am PDT)
├── .streamlit/
│   ├── config.toml                     # toolbarMode = "minimal"
│   └── secrets.toml.example            # committed template for .streamlit/secrets.toml
├── start.sh                            # starts the dashboard: mode menu, venv, packages, Ollama, warm-up, browser
├── requirements-research.txt           # extra package for local research mode
├── AGENTS.md                           # AI-agent-facing architecture doc
└── readme.md
# (scripts/ is gitignored — operator-only files)
```

---

## Useful Tips

- Run the other commands with `.venv/bin/python`, or after `source .venv/bin/activate`
- Use `-m src.*` to avoid import errors
- If data looks stale → rerun `python -m src.main`
- If missing history → run `python -m src.backfill.backfill_10y`
- If index membership is outdated → run `python -m src.sync_constituents`

---

## Related

- [readme.md](../readme.md): what the app does and how to start it
- [user-guide.md](user-guide.md): every tab, for people using the dashboard
- [research-mode.md](research-mode.md): research mode data flow and diagram
- [deployment.md](deployment.md): Neon, GitHub Actions, the server and day-2 operations
- [self-hosting.md](self-hosting.md): your own server behind Caddy
- [database-setup.md](database-setup.md): table and read-only role SQL
- [AGENTS.md](../AGENTS.md): module, schema and constraint reference

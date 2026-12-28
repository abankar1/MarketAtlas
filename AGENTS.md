# MarketAtlas — Agent Context

This file describes the MarketAtlas codebase for AI agents. It covers architecture,
data flow, every significant file and function, database schema, CLI contracts,
caching, and known behavioral constraints.

---

## Project Identity

**Type:** Streamlit dashboard + Python data pipeline + Anthropic LLM-backed Ask AI tab  
**Purpose:** Track and visualize price performance of S&P 500, NASDAQ-100, and Dow 30 constituents; answer natural-language questions about historical price/volume.  
**Stack:** Python 3.12 (server, GitHub Actions) / 3.14 (local), Streamlit, PostgreSQL (hosted on Neon), psycopg3, Plotly, Pandas, Marketstack API, Anthropic API.  
**Hosting:** a Linux server behind Caddy serves the dashboard at marketatlas.fyi (`deploy/`, [docs/self-hosting.md](docs/self-hosting.md)) and deploys the `release` branch on a timer; GitHub Actions runs the daily-update job (cron in `.github/workflows/daily-update.yml`) from `main`. marketatlas.streamlit.app, where the dashboard used to run, only redirects to marketatlas.fyi; the redirect is a one-file Streamlit Community Cloud app kept outside this repo.  
**Working directory:** repo root (all `python -m` commands run from here)  
**Local research mode (optional, off by default):** on the owner's machine, everyday Ask AI questions can run on a local Ollama model and "why" questions on a research team built with the Claude Agent SDK. The deployed app can turn on the research team (Deep research) with `research_agents = true` in its settings, capped per visitor (`research_visitor_limit`), per server (`research_daily_limit`) and in how many run at once (`research_max_concurrent`); the local model is never used there. See *Local Research Mode* below.

---

## Repository Layout

```
repo root/
├── src/
│   ├── config/
│   │   ├── configuration.json          # real credentials — git-ignored (local-dev fallback)
│   │   ├── configuration.json.example  # committed placeholder
│   │   └── settings.py                 # 3-source loader: st.secrets → env vars → JSON file
│   ├── db/
│   │   ├── connection.py               # psycopg.connect() wrapper
│   │   ├── readonly.py                 # sqlglot validator + readonly executor (Ask AI tab)
│   │   └── repositories.py             # all SQL — upserts, fetches, OHLCV, nl_queries log, usage_events log
│   ├── ai/
│   │   ├── __init__.py
│   │   ├── client.py                   # Anthropic Messages API wrapper (httpx); base_url → local Ollama
│   │   ├── local_server.py             # starts Ollama on first use, stops it on exit; model-on-disk check
│   │   ├── query_templates.py          # pre-approved SQL templates + render() (Ask AI primary path)
│   │   ├── intent_router.py            # Claude call: question → template name + params
│   │   ├── nl_to_sql.py                # free-form NL → SQL fallback
│   │   ├── narrate.py                  # 1-line answer + suggested follow-up questions for a SQL result
│   │   ├── recap.py                    # daily market recap (facts in SQL, 2-3 AI sentences) → market_recaps
│   │   ├── suggest_templates.py        # CLI: draft new templates from nl_queries, for human review
│   │   ├── eval_router.py              # CLI: router accuracy + latency on a model (local by default)
│   │   ├── memory.py                   # ConversationTurn + transcript helpers (multi-turn Ask AI memory)
│   │   └── cache.py                    # process-wide LRU+TTL caches; PROMPT_VERSION invalidation
│   ├── research/                       # local research mode only (needs requirements-research.txt)
│   │   ├── __init__.py
│   │   ├── tools.py                    # in-process MCP data tools on the readonly role + ResearchContext
│   │   ├── agents.py                   # lead prompt + company / macro / fact-checker AgentDefinitions
│   │   ├── orchestrator.py             # Agent SDK options, run-cap hook, run loop → ResearchResult; record/replay
│   │   ├── cassettes.py                # recorded runs: SDK messages as tagged JSON, save/load
│   │   ├── suite.py                    # CLI: FAANG + NVDA scenarios, --record (billed) / --replay (free), checks, REPORT.md
│   │   └── smoke.py                    # CLI: one research question → trail, agent count, cost
│   ├── marketdata/
│   │   ├── client.py                   # Marketstack REST client
│   │   ├── news_client.py              # Marketaux client (headlines + sentiment)
│   │   └── trading_days.py             # close_time (4pm New York), market holidays, biggest_move, utc_day_bounds
│   ├── services/
│   │   ├── constituent_sync.py         # live sync from Wikipedia constituent tables
│   │   ├── daily_bar_importer.py       # incremental OHLCV importer
│   │   ├── split_adjuster.py           # rescales adj_* of bars stored before a split
│   │   └── sector_classifier.py        # GICS sector logic + Claude API fallback
│   ├── backfill/
│   │   └── backfill_10y.py             # one-time historical backfill
│   ├── dashboard/
│   │   ├── app.py                      # Streamlit entry point — config, tabs, filter row, usage_events logging
│   │   ├── data.py                     # DB queries + session-level LRU caches
│   │   ├── charts.py                   # Plotly figure builders (treemap + candlestick)
│   │   ├── indicators.py               # pure-pandas technical indicator functions
│   │   ├── heatmap.py                  # Heatmap tab renderer + top-5 movers strip + CSV export
│   │   ├── sector_synopsis.py          # Sector Synopsis tab renderer
│   │   ├── stock_detail.py             # Stock Detail tab renderer + CSV export + badges
│   │   ├── index_overlap.py            # Index Overlap tab renderer (HIDDEN — see _TABS)
│   │   ├── news.py                     # News tab — Marketaux per-symbol headlines + sentiment
│   │   ├── day_news.py                 # "Headlines that day": a day's move + headlines between two closes
│   │   ├── ask.py                      # Ask AI tab — multi-turn router → template OR AI-SQL fallback
│   │   ├── ask_research.py             # research answers: live progress, logging, data + trail expanders
│   │   ├── research_limits.py          # Deep research limits: per visitor (IP or session), per server, at once
│   │   ├── visitors.py                 # visitor's IP (proxy header) + ?ref= link tag: usage log, research limits
│   │   ├── ask_charts.py               # chart for an Ask AI answer (bar / line / none)
│   │   └── warmup.py                   # start.sh: one headless run (websocket) before the browser opens
│   ├── load_sectors.py                 # CLI: apply/check/export gics_sectors.json
│   ├── sync_constituents.py            # CLI: standalone constituent sync
│   ├── fix_splits.py                   # CLI: one-off split repair (dry run by default)
│   └── main.py                         # CLI: daily orchestrator (sync + prices)
├── data/
│   └── gics_sectors.json               # static {symbol: gics_sector} map (532 symbols)
├── docs/
│   ├── development.md                  # developer guide: config, data jobs, Ask AI, CLI, layout
│   ├── research-mode.md                # research mode data flow, end to end (OKF frontmatter)
│   ├── architecture/                   # system design diagram: HTML source, 16x9 PNG, render.py
│   ├── user-guide.md                   # End-user dashboard guide (readme.md is the user-facing intro)
│   ├── deployment.md                   # Neon + GHA + server runbook, day-2 operations
│   ├── self-hosting.md                 # own server: Caddy, systemd limits, deploy key, timer deploys
│   └── database-setup.md               # Table + read-only role SQL
├── deploy/                             # self-hosting files (docs/self-hosting.md); no secrets
│   ├── systemd/                        # marketatlas.service (CPU/memory caps, sandbox) + deploy timer
│   ├── caddy/marketatlas.caddy         # TLS site; sets X-Real-IP for the research limits
│   ├── fail2ban/                       # two bans on the site's access log: page requests, all requests
│   ├── deploy.sh                       # pull release, install, restart, health check, roll back
│   └── marketatlas.env.example         # the server's settings file, keys only
├── tests/
│   ├── test_ai_cache.py                # Cache key + TTL tests
│   ├── test_batch_import.py            # batched Marketstack top-up
│   ├── test_split_adjuster.py          # split detection + importer hook
│   ├── test_intent_router.py           # Routing + parsing tests
│   ├── test_nl_to_sql_parsing.py       # response-parsing tests
│   ├── test_query_templates.py         # template render + ParamSpec tests
│   ├── test_validate_sql.py            # SQL validator safety tests
│   ├── test_ask_charts.py              # which answers get which chart
│   ├── test_narrate_recap.py           # follow-up parsing + recap facts
│   ├── test_day_news.py                # headlines-that-day day pick + close times
│   ├── test_ai_client_local.py         # local (Ollama) vs Anthropic payloads, bare-JSON router fallback
│   ├── test_research_tools.py          # research data tools: input checks, formatting, headline cap
│   ├── test_research_caps.py           # agent-run cap hook, run isolation, result helpers
│   ├── test_research_mode_ai.py        # router/narrate research hints, cache-key separation, why detector
│   ├── test_research_cassettes.py      # record → replay matches, missing cassette fails, suite checks
│   ├── test_research_limits.py         # per-visitor / server / at-once research limits, visitor key, settings
│   ├── test_visitors.py                # visitor IP from the proxy header, ?ref= tag read and dropped
│   ├── test_launch_modes.py            # start.sh modes: MARKET_ATLAS_MODE overrides
│   └── cassettes/research/             # recorded research runs (*.json) + REPORT.md
├── .github/workflows/
│   ├── daily-update.yml                # GHA cron: market data refresh Tue/Thu/Sat at 09:17 UTC
│   └── weekly-sectors.yml              # GHA cron: Sat 12:23 UTC, fills missing sectors from Wikipedia (no paid API)
├── .streamlit/
│   ├── config.toml                     # toolbarMode = "minimal"
│   ├── secrets.toml.example            # committed template for .streamlit/secrets.toml
│   └── secrets.toml                    # git-ignored — real secrets if testing locally
├── start.sh                            # the one way to start the dashboard locally (asks for a launch mode)
├── requirements-research.txt           # + claude-agent-sdk, for local research mode only
├── AGENTS.md                           # this file
└── readme.md                           # user-facing intro + how to start (developer detail: docs/development.md)
# scripts/ is gitignored — operator-only files (DB setup SQL with passwords,
# migrations, backup helpers) live there but are not part of the published repo.
```

---

## Configuration

`src/config/settings.py::load_settings()` reads from three sources, **in priority
order** — the first source with a non-empty `db_url` wins:

1. **`st.secrets`** — `.streamlit/secrets.toml` (git-ignored; for local
   Streamlit testing, or a host's secrets UI). Keys may be flat or nested
   under `[market_atlas]`.
2. **Environment variables** (uppercase form: `DB_URL`, `MARKETDATA_TOKEN`,
   `ANTHROPIC_API_KEY`, …) — used by the GitHub Actions jobs and by the
   server, whose systemd unit loads them from `/etc/marketatlas/marketatlas.env`.
3. **`src/config/configuration.json`** — local-dev fallback (git-ignored).

The same code therefore runs unchanged on the server, in GHA, and locally.

**Launch modes.** `start.sh` asks for a mode and exports it as
`MARKET_ATLAS_MODE`; `load_settings()` then applies `apply_launch_mode()`,
which overrides only the local-only keys for that run:

| Mode | `research_agents` | `research_replay` | `local_model` |
|------|-------------------|-------------------|---------------|
| `recorded` (default) | on | on (`research_record` off) | as configured |
| `live` | on | off | as configured |
| `local` | off | off | as configured, else `DEFAULT_LOCAL_MODEL` |
| `standard` | off | off | `""` (as deployed) |

Unset (the server, GHA) changes nothing; an unknown mode raises.

### Required + optional fields

```jsonc
{
  "db_url": "postgresql://user:pass@host:port/dbname",                  // required
  "marketdata_token": "your_marketstack_key",                            // required
  "db_url_readonly": "postgresql://atlas_reader:...@host:port/dbname",  // optional — Ask AI safety
  "days": 1000,
  "api_sleep_seconds": 0.2,
  "anthropic_api_key": "sk-ant-...",            // required for Ask AI + sector classifier
  "anthropic_model": "claude-haiku-4-5",
  "marketaux_token": "...",                     // optional — News tab headlines
  // Local research mode — set only in a local configuration.json
  "local_model": "qwen3.8:27b",                 // everyday Ask AI steps on Ollama; "" = anthropic_model
  "local_model_url": "http://localhost:11434",  // default
  "research_agents": false,                     // true = "why" questions go to the research team
  "research_model": "claude-sonnet-5-5",        // the lead agent; the specialists are always Sonnet 5.5
  "research_budget_usd": 1.5,                   // hard spending cap per research question
  "research_daily_limit": 10,                   // live research questions per server per day (replays free)
  "research_visitor_limit": 3,                  // live research questions per visitor per day
  "research_max_concurrent": 2,                 // live research runs at once on this server
  "client_ip_header": "",                       // e.g. "X-Real-IP" behind Caddy: the usage log records IPs, research limits count them
  "research_record": false,                     // true = save each live research run as a cassette
  "research_replay": false                      // true = answer research questions from cassettes (no Claude calls)
}
```

Field names matter: use `db_url` and `marketdata_token` — not `database_url` or
`marketstack_access_key`.

`db_url_readonly` is the connection string for the `atlas_reader` Postgres role
used by the Ask AI tab to execute LLM-generated SQL. The role has SELECT-only
privileges and a per-connection `statement_timeout=15s` set by `execute_safe()`.
A template for creating this role lives in `docs/deployment.md` Phase 1.

The example template `.streamlit/secrets.toml.example` is committed; the real
`secrets.toml` is git-ignored.

---

## Database Schema

All tables are in the `public` schema.

### `public.assets`
Primary metadata table. One row per symbol.

| Column          | Type        | Notes                              |
|-----------------|-------------|------------------------------------|
| symbol          | TEXT PK     |                                    |
| name            | TEXT        | Company display name               |
| exchange_code   | TEXT        |                                    |
| exchange        | TEXT        |                                    |
| asset_type      | TEXT        |                                    |
| price_currency  | TEXT        |                                    |
| last_refreshed  | DATE        | Date of most recent bar fetch      |
| gics_sector     | TEXT        | GICS sector string or NULL         |
| updated_at      | TIMESTAMPTZ |                                    |

### `public.daily_bars`
Time-series table, indexed on `ts`. One row per symbol per trading day.

| Column      | Type        | Notes                   |
|-------------|-------------|-------------------------|
| symbol      | TEXT        | FK → assets             |
| ts          | TIMESTAMPTZ | PK with symbol          |
| open        | NUMERIC     |                         |
| high        | NUMERIC     |                         |
| low         | NUMERIC     |                         |
| close       | NUMERIC     |                         |
| volume      | BIGINT      |                         |
| adj_open    | NUMERIC     |                         |
| adj_high    | NUMERIC     |                         |
| adj_low     | NUMERIC     |                         |
| adj_close   | NUMERIC     |                         |
| adj_volume  | BIGINT      |                         |
| split_factor| NUMERIC     |                         |
| dividend    | NUMERIC     |                         |

Queries filter `ts` directly (see `utc_day_bounds` in `data.py` and constraint 18) and cast `(ts AT TIME ZONE 'UTC')::date` only in the SELECT list.

### `public.sp500_constituents` / `nasdaq100_constituents` / `dow30_constituents`
Index membership tables. Schema differs slightly per table (column name for company differs),
but all share:

| Column       | Type        | Notes                                        |
|--------------|-------------|----------------------------------------------|
| symbol       | TEXT PK     |                                              |
| is_active    | BOOLEAN     | DEFAULT TRUE; FALSE = soft-deleted           |
| removed_date | DATE        | Set when soft-deleted                        |
| updated_at   | TIMESTAMPTZ |                                              |

The company name column is `security` in sp500_constituents and `company` in the other two.

**Active constituent query pattern:**
```sql
WHERE is_active IS NOT FALSE
```
This pattern (not `= TRUE`) handles NULL values in legacy rows that predate the column.

### `public.nl_queries`
Audit log for the Ask AI tab. One row per natural-language question, success or failure.

| Column                  | Type        | Notes                                       |
|-------------------------|-------------|---------------------------------------------|
| id                      | BIGSERIAL PK |                                            |
| ts                      | TIMESTAMPTZ | DEFAULT NOW()                               |
| question                | TEXT        | Raw user input                              |
| generated_sql           | TEXT        | Rendered template SQL or AI-generated SQL; NULL if generation failed |
| status                  | TEXT        | success / unsafe_sql / timeout / cannot_answer / generation_error / execution_error / ai_error; research rows also budget_exceeded / max_turns |
| error_message           | TEXT        |                                             |
| row_count               | INTEGER     |                                             |
| duration_ms             | INTEGER     |                                             |
| input_tokens            | INTEGER     | Total across router + (if invoked) AI-SQL generator |
| output_tokens           | INTEGER     |                                             |
| cache_read_tokens       | INTEGER     | Prompt cache hits                           |
| cache_creation_tokens   | INTEGER     | Prompt cache writes                         |
| path                    | TEXT        | `'template'`, `'ai_sql'` or `'research'` (local research mode) — which path served the question |
| template_name           | TEXT        | Matched template (e.g. `'sector_count_by_index'`); NULL on AI-SQL path |
| template_params         | JSONB       | Bound parameter dict for replay; NULL on AI-SQL path. Research rows: `{cost_usd, agents, lead_model, fact_checked, searches, pages}` |
| from_cache              | BOOLEAN     | TRUE if served from the in-process LLM cache (no API call) |
| raw_response            | TEXT        | Raw model output (router JSON or `<sql>` block) for replay/debugging. Research rows: JSON trail (agents + reports, searches, pages, data-tool calls, session id) |

Created by `scripts/create_nl_queries_table.sql` then extended by follow-up
migration scripts. Indexed on `ts DESC`, `status`, `path`, `template_name`, and
`from_cache`.

### `public.market_recaps`
One AI-written market recap per trading day, shown on the Heatmap tab.
Created on first write by `src/ai/recap.py::ensure_table()`.

| Column        | Type        | Notes                                      |
|---------------|-------------|--------------------------------------------|
| trading_day   | DATE PK     | Latest close the recap describes           |
| recap         | TEXT        | 2-3 sentences (Markdown, tickers in bold)  |
| facts         | JSONB       | The numbers the model was given            |
| model         | TEXT        |                                            |
| input_tokens  | INTEGER     |                                            |
| output_tokens | INTEGER     |                                            |
| created_at    | TIMESTAMPTZ | DEFAULT now()                              |

### `public.usage_events`
Lightweight lifecycle log: one row per session load, one row per tab click.
Auto-created on first insert by `_ensure_usage_events_table()` in `repositories.py`,
which also adds `ip` and `source` to a table created before them.

| Column     | Type        | Notes                                        |
|------------|-------------|----------------------------------------------|
| id         | BIGSERIAL PK |                                             |
| ts         | TIMESTAMPTZ | DEFAULT NOW()                                |
| session_id | TEXT        | UUID generated once per browser session in `app.py` |
| event_type | TEXT        | `'session_load'` or `'tab_change'`           |
| from_tab   | TEXT        | `NULL` for `session_load`; previous tab for `tab_change` |
| to_tab     | TEXT        | Initial tab (`session_load`) or destination (`tab_change`) |
| user_agent | TEXT        | Browser User-Agent, read once per session      |
| is_mobile  | BOOLEAN     | Coarse phone flag from the User-Agent (iPad counts as desktop) |
| ip         | INET        | Visitor's address from `client_ip_header`; `session_load` rows only, NULL without the setting |
| source     | TEXT        | `?ref=` tag of the link the visit came in on (`streamlit.app` for the old address); `session_load` rows only |

Indexed on `ts DESC` and `session_id`. Writes are fire-and-forget via daemon
threads so a tab click is never blocked on cloud-DB latency. See `log_usage_event`
in `repositories.py`.

---

## Data Flow

### Daily Update (`src/main.py`)
1. Calls `ConstituentSyncService.sync_all()` (unless `--skip-sync`)
2. For newly added symbols, calls `ensure_sectors()` for classification
3. Fetches active symbols from all three index tables
4. Deduplicates across indices
5. Symbols that already have bars → `DailyBarImporter.import_batch()` (100 symbols per Marketstack call, ~6 calls; Marketstack still bills one request per symbol, ~550 per run; the run log prints both numbers)
6. Symbols with no bars yet → `DailyBarImporter.import_symbol()` one at a time (long first fetch)
7. Prints any splits rescaled this run, the Marketstack request count and how many symbols are current through the latest trading day. Exits non-zero only if the batched top-up fails; a single unservable new ticker does not fail the job. API keys are redacted from error output.
8. If the top-up succeeded and an Anthropic key is set, writes the market recap for the latest full trading day (`src/ai/recap.py::run`, one Haiku call, skipped if that day already has one). A recap failure is logged and never fails the job.

### Batched Top-up (`DailyBarImporter.import_batch`)
1. `latest_bar_dates(symbols)` → one query for every symbol's latest bar date
2. Sort symbols by latest date and chunk into groups of 100 (`MarketDataClient.MAX_SYMBOLS_PER_REQUEST`) so one lagging symbol doesn't widen the date range for the others
3. Per chunk: `client.fetch_eod_batch(chunk, oldest_latest - 3 days, today)` → one request unless the result exceeds 1000 rows
4. Rows grouped by their `symbol` field (dot class shares like `BRK.B` mapped back to `BRK-B`), then upserted per symbol (`_store`, which also runs the split check below); one commit per chunk

### Constituent Sync (`src/services/constituent_sync.py`)
1. `fetch_remote(index_name)` → HTTP GET Wikipedia page, parse table with `id="constituents"` via `pandas.read_html`, normalize symbols (BRK.B → BRK-B)
2. `fetch_current_active(index_name)` → DB query for active symbols
3. Diff: `additions = remote - active`, `removals = active - remote`
4. `upsert_additions()` → INSERT ON CONFLICT for constituent table + minimal assets row
5. `soft_delete_removals()` → UPDATE SET is_active=FALSE, removed_date=CURRENT_DATE
6. Returns `SyncResult(index_name, added, removed, unchanged)`

Dry run skips steps 4–5 but still runs `ensure_schema()`.

### Incremental Bar Import (`src/services/daily_bar_importer.py`)
1. `_latest_stored_bar_date(symbol)` → `SELECT max(ts)::date FROM daily_bars WHERE symbol = %s`
2. Computes days to fetch: `(today - last_date).days + 5` (5-day overlap buffer)
3. If 0 days needed, returns immediately
4. `client.fetch_daily(symbol, days)` → Marketstack EOD API
5. `repositories.upsert_asset()` → updates metadata
6. `repositories.upsert_daily_bars()` → bulk upsert via `executemany`
7. Split check: for each fetched bar with a detectable `split_factor` (≥1.5× or ≤1/1.5×) that isn't already stored with that factor, `split_adjuster.fix_symbol()` rescales the older bars still on the pre-split scale (same transaction). Recorded in `importer.split_fixes`
8. `conn.commit()`

Max days per request: 1000.

### Split adjustment (`src/services/split_adjuster.py`)
Marketstack adjusts older bars for a split only in data it serves after the
split, and the importer never refetches old bars, so their `adj_*` values stay
on the old scale. Repair is local, from stored data only:
`adj_open/high/low/close /= factor`, `adj_volume *= factor`.

`find_stale_rows(bars, split_dates=None) -> {ts: divisor}` walks back from
each split row (newest first) comparing each row's `adj_close` with its
corrected newer neighbour. A jump within ±15% of the factor starts a stale
block (only within `WINDOW_DAYS`=366 before the split row; the real jump is
often days or months before the dated split row); the block ends when a row is
back on the corrected scale (patchy refetched rows); the walk stops at a gap
of more than 30 days (reused tickers). Factors under 1.5× (spin-off
adjustments like 1.03) are skipped because a normal daily move is that big.
A fixed series has no jump left, so re-running finds nothing.

`python -m src.fix_splits` applies the same check to every stored split; dry
run by default, `--apply` writes (one commit per symbol).

### Dashboard Data Query (`src/dashboard/data.py → fetch_treemap_data`)
SQL pattern:
1. CTE `universe` — joins assets to the relevant constituent table(s), filters `is_active IS NOT FALSE`
2. CTE `start_px` — `DISTINCT ON (symbol) ORDER BY ts ASC` within date range
3. CTE `end_px` — `DISTINCT ON (symbol) ORDER BY ts DESC` within date range
4. Final SELECT computes `return_pct` and `dollar_volume`
5. Rows with NULL `return_pct` or `dollar_volume` are dropped

---

## Dashboard Architecture

The dashboard is split into one entry-point module and several supporting modules:

| Module | Responsibility |
|--------|---------------|
| `app.py` | Page config, small global stylesheet, header, native `st.tabs` (only the open tab runs), filter row at the top of each tab (Heatmap sectors, index, time range, Custom dialog), lifecycle logging (`session_load` / `tab_change` → `usage_events`). Sets the process clock to `APP_TZ` (America/Los_Angeles), so "today", the range presets, the data-age note, the Ask AI daily limit and log times are Pacific; market close times stay in New York time. Developer mode adds a cache sidebar. |
| `data.py` | `connect`, `build_universe_sql`, `fetch_treemap_data`, `fetch_available_date_bounds`, `fetch_index_overlap`, `get_treemap_data_cached`, `get_ohlcv_cached`, LRU cache helpers |
| `charts.py` | `build_fig` (treemap), `build_detail_fig` (multi-panel candlestick), `build_compare_fig` (multi-symbol rebased) |
| `indicators.py` | Pure-pandas indicator computations — no Streamlit or DB dependencies |
| `heatmap.py` | `render_heatmap_tab` — market recap card (latest stored recap), top-5 / bottom-5 movers strip (one HTML grid; each card shows latest close, % and $ change), Worst→Best colour key, Finviz-style treemap. Palette selector and ranked-table view are hidden but kept in code. |
| `sector_synopsis.py` | `render_sector_synopsis_tab` (entry point) + `render_sector_synopsis` (`@st.fragment`) |
| `stock_detail.py` | `render_stock_detail` (`@st.fragment`) — symbol picker, index membership badges, candlestick chart, OHLCV CSV export, Compare-mode multi-symbol chart |
| `index_overlap.py` | `render_index_overlap_tab` — present in code but **hidden** from the tab strip (still renderable if the tab is re-added to `_TABS`) |
| `news.py` | `render_news_tab` — Marketaux per-symbol headlines + sentiment chips; `render_article_card` is shared with `day_news.py` |
| `day_news.py` | `render_day_headlines(symbol, row, token)` — one day's close-to-close move plus up to 3 Marketaux headlines published between the previous close and that close (4pm New York), sorted by entity match. Worded as "headlines that day", never as a cause. `biggest_move(moves)` picks the default day. Used by Stock Detail and the Heatmap movers; headlines load only on a click |
| `ask.py` | `render_ask_tab` — multi-turn router → template OR free-form NL→SQL fallback → `validate_sql` → `execute_safe` on the readonly role → 1-line answer, chart (`ask_charts.py`) with the table folded under it, and on the newest answer "Open in Stock Detail" buttons + suggested follow-ups. Question limits: 20 per session per hour, 300 per server per day |
| `ask_research.py` | Research answers (local research mode): `looks_like_why`, `render_thinking` (live progress lines), `run_with_progress`, `log_research` (`path='research'`), `render_research_entry` (answer, "Numbers and headlines the team used" and "Research trail" expanders, budget/turn-limit warnings) |
| `visitors.py` | `client_ip` (first address in a proxy header, IPv4 unwrapped from IPv6), `link_source` (the `?ref=` tag), `session_ip` (this session's, only from the configured header) and `take_link_source` (reads the tag, then drops it from the address bar). Used by the `session_load` row and the research limits |
| `ask_charts.py` | `build_answer_chart(df, hint)` — horizontal bars for rankings (green/red by sign for returns), lines for time series (one per symbol, up to 8), or None when a table says it better |

### Tab Navigation

Tabs are native `st.tabs` with `key="active_tab"` and an `on_change` callback.
With `on_change` set, Streamlit tracks the selected tab and each tab's `.open`
is True only for the selected one, so `main()` runs only the open tab's code
(e.g. Ask AI never waits on the treemap query).

```python
# src/dashboard/app.py
# Index Overlap is intentionally omitted from the visible strip; its render
# branch and import remain in place so re-enabling is a one-line change.
_TABS = ["Heatmap", "Ask AI", "Sector Synopsis", "Stock Detail", "News"]
tabs = st.tabs(_TABS, key="active_tab", default=_TABS[0],
               on_change=_on_tab_change, kwargs={"db_url": db_url})
# _on_tab_change fires a fire-and-forget log_usage_event(..., 'tab_change', ...).
```

### Filter row and time range

Each tab except Ask AI starts with one filter row (`_render_filter_row`, a
horizontal `st.container(key="filter_row")`): on the Heatmap the sector
multiselect comes first, then index and time range; Sector Synopsis, Stock
Detail and News show just index and time range. Ask AI has no filter row,
since questions carry their own index and dates. The row is drawn before the tab loads its data, so it stays in place
under the loading spinner. Sector options come from the cached
`fetch_index_overlap` (`_sector_options`), not from the price data. On phones,
CSS on the widgets' `st-key-*` classes puts sectors on its own line and index
+ time range side by side. Both selectboxes use `filter_mode=None` so phones
don't open a keyboard.

The sector multiselect is only drawn on the Heatmap and the index dropdown
not on Ask AI, so `main()` re-assigns `st.session_state["heatmap_sector_filter"]`
and `["index_choice"]` at the top of each run; otherwise Streamlit drops a
widget's state on runs where it isn't drawn. Selections not
in the current universe are dropped before the widget renders.

The range lives in plain session keys, not widget keys: `range_preset`
(`"24H"`, `"1W"`, `"1M"`, `"3M"`, `"6M"`, `"1Y"`, or `None` for custom) and
`custom_range` (a date tuple). `_resolve_range()` turns them into
`(date_from, date_to, label)` each run, clamped to the data, so presets roll
forward with new data. The dropdown (`range_choice`) is re-synced from
`range_preset` before it renders, except on the run that opens the Custom
dialog. `main()` opens the dialog after the tab loop (outside the tab
containers); it applies the range once both dates are picked and calls
`st.rerun()`, and `on_dismiss` restores the dropdown.

---

## Key Functions Reference

### `src/dashboard/app.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `load_config` | `() -> dict` | Delegates to `src.config.settings.load_settings()` (st.secrets / env vars / JSON file). Returns `{}` on missing config so caller can show a friendly error. |
| `_preset_dates` | `(key: str, prev_day=None) -> (date, date)` | Compute (date_from, date_to) for a preset key. `"24H"` starts at `prev_day` (previous trading day, from `fetch_previous_trading_day`) so the range spans two closes |
| `_resolve_range` | `(min_day, end_max_day, prev_day) -> (date, date, str)` | Current range from `range_preset` / `custom_range`, clamped to the data, plus its heading label |
| `_render_filter_row` | `(span_label, sector_options=None) -> None` | Filter row at the top of each tab: sector multiselect (Heatmap only, when `sector_options` is given), index and time-range dropdowns |
| `_sector_options` | `(db_url, index_key) -> list[str]` | Sectors present in the selected universe, from the cached `fetch_index_overlap` |
| `_custom_range_dialog` | `(min_day, end_max_day, current) -> None` | `@st.dialog` range calendar for **Custom**; writes `range_preset=None` + `custom_range` and reruns. `on_dismiss` puts the dropdown back on the active range |
| `_on_tab_change` | `(db_url: str = "") -> None` | `st.tabs` on_change; logs `tab_change` to `usage_events` (fire-and-forget) |
| `_ask_ai_setup` | `(cfg, db_url_readonly) -> (AIClient \| None, ResearchConfig \| None, str \| None)` | Ask AI client (local Ollama model when `local_model` is set, else `anthropic_model`), research config when `research_agents` is on, and any setup problem to show |
| `main` | `() -> None` | Streamlit entry point. Generates `_session_id` (UUID) once per session. Logs `session_load` (with `to_tab='Heatmap'`, the visitor's IP and the link's `?ref=` tag) once per session, gated by `_app_load_persisted`. |

### `src/dashboard/data.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `connect` | `(db_url: str)` | Borrows a connection from a per-process `psycopg_pool.ConnectionPool` (`@st.cache_resource`; max 4, idle connections close after 240s so Neon can scale to zero). Use as `with connect(db_url) as conn:` |
| `utc_day_bounds` | `(date_from, date_to) -> {ts_from, ts_to}` | Half-open UTC timestamp bounds so queries filter `ts` directly (index-friendly) |
| `build_universe_sql` | `(index_key: str) -> str` | Returns CTE SQL for the selected universe |
| `fetch_treemap_data` | `(conn, index_key, date_from, date_to) -> DataFrame` | Core heatmap query |
| `fetch_available_date_bounds` | `(db_url, index_key) -> (date, date)` | Min/max bar dates (plain min/max on `ts`; `index_key` unused since all indexes share trading days); `@st.cache_data` TTL=1h |
| `fetch_previous_trading_day` | `(db_url, before) -> date` | Latest trading day before `before`; used by the 24-hour range; TTL=1h |
| `fetch_latest_recap` | `(db_url) -> (date, str) \| None` | Newest row of `market_recaps`; None if none or the table is missing; TTL=1h |
| `fetch_daily_moves` | `(db_url, symbol, date_from, date_to) -> DataFrame` | Per-day `date, prev_date, close, change_pct` (adjusted close vs previous close) for days after `date_from`, newest first; TTL=1h |
| `get_day_news_cached` | `(token, symbol, after, before) -> list[dict]` | Marketaux headlines between two times (`NewsClient.fetch_news_between`, 3 max on the free plan); `@st.cache_data` 12h |
| `fetch_index_overlap` | `(db_url) -> DataFrame` | Per-symbol boolean index-membership flags; `@st.cache_data` TTL=3600s. Columns: `symbol`, `name`, `sector`, `in_sp500`, `in_nasdaq100`, `in_dow30` |
| `_get_session_cache` | `() -> OrderedDict` | Returns (or creates) the treemap LRU cache from session_state |
| `get_treemap_data_cached` | `(db_url, index_key, date_from, date_to, cache_size=24) -> DataFrame` | Session-level LRU wrapper for treemap data |
| `_get_ohlcv_cache` | `() -> OrderedDict` | Returns (or creates) the OHLCV LRU cache from session_state |
| `get_ohlcv_cached` | `(db_url, symbol, date_from, date_to, cache_size=20) -> DataFrame` | Session-level LRU wrapper for OHLCV data |

### `src/dashboard/charts.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `build_fig` | `(df, color_range, color_scale, values_col, tile_values=False) -> Figure` | Builds Plotly treemap colored by percentile rank, sized by dollar volume. `tile_values=True` (the Heatmap always passes it) prints price + return % on each tile |
| `fmt_usd` | `(value, signed=False) -> str` | `$1,234` from 1,000 up, `$123.45` below; `signed` adds `+`/`-`. Used by tiles and mover cards |
| `build_detail_fig` | `(df, symbol, active: list[str], view_from=None) -> Figure` | Builds dynamic multi-panel candlestick figure. Callers load `INDICATOR_WARMUP_DAYS` (120) of extra history; indicators are computed on all of it and every trace is trimmed to start at `view_from` |

`build_detail_fig` layout rules:
- **Row 1**: Candlestick + price overlays (SMA 20/50, EMA 20, Bollinger Bands)
- **Row 2**: Volume bars (green/red)
- **Rows 3+**: Optional sub-panels in fixed order — RSI → MACD → ATR → OBV
- Row heights and figure height computed dynamically from the number of active sub-panels.

### `src/dashboard/indicators.py`

All functions are pure pandas — no Streamlit or DB imports.

| Function | Signature | Returns | Min bars |
|----------|-----------|---------|----------|
| `compute_sma` | `(close: Series, window: int)` | `Series` | `window` |
| `compute_ema` | `(close: Series, window: int)` | `Series` | `window` |
| `compute_bollinger_bands` | `(close: Series, window=20, num_std=2.0)` | `DataFrame`: `bb_upper`, `bb_mid`, `bb_lower` | 21 |
| `compute_rsi` | `(close: Series, window=14)` | `Series` named `"RSI"` | 15 |
| `compute_macd` | `(close: Series, fast=12, slow=26, signal=9)` | `DataFrame`: `macd`, `signal`, `histogram` | 35 |
| `compute_atr` | `(high, low, close: Series, window=14)` | `Series` named `"ATR"` | 15 |
| `compute_obv` | `(close: Series, volume: Series)` | `Series` named `"OBV"` | 2 |

### `src/dashboard/heatmap.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `render_ranked_table` | `(df, color_range) -> None` | Renders sortable table of all stocks by return % with RdYlGn coloring |
| `_build_export_csv` | `(df) -> bytes` | Builds in-memory CSV: symbol, name, sector, return_pct, dollar_volume, percentile_rank |
| `_exceeds_three_months` | `(d_from, d_to) -> bool` | Calendar-month guard — True if span is strictly > 3 months |
| `render_heatmap_tab` | `(df, index_key, date_from, date_to, size_by="dollar_volume", sectors=None, phone=False, recap=None, db_url="", news_token="") -> None` | Heatmap tab body for the selected `sectors` (all when empty): recap card, movers strip, mover headline pills (`_render_mover_headlines`, a fragment; needs `news_token`), colour key, treemap. The sector dropdown is drawn by app.py |

CSV export is disabled (`disabled=True`, empty data) when the date range exceeds 3 calendar months.

### `src/dashboard/sector_synopsis.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `_fmt_dollar` | `(v: float) -> str` | Compact dollar formatter: `$1.2B` / `$450.3M` / `$12.5K` / `$999` |
| `render_sector_synopsis` | `(df, sector, range_label, db_url, date_from, date_to) -> None` | `@st.fragment` — KPI row + ranked bar chart + inline stock detail on click |
| `render_sector_synopsis_tab` | `(df, range_label, db_url, date_from, date_to) -> None` | Tab entry point — sector selectbox + calls fragment |

KPI row uses `st.caption` for the period label, then one HTML grid (`.ma-kpis`, styles in app.py): a single row on desktop, two per row on phones. The selectbox is **outside** the fragment so changing the sector triggers a full rerun.

### `src/dashboard/stock_detail.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `_exceeds_three_months` | `(d_from, d_to) -> bool` | Calendar-month guard (same logic as heatmap.py) |
| `render_stock_detail` | `(df, db_url, date_from, date_to, news_token="") -> None` | `@st.fragment` — symbol picker, index membership badges, indicator multiselect, candlestick chart, OHLCV CSV export, and with `news_token` a "Headlines that day" day picker + button |

Symbol selection design:
- Stores only the raw ticker in `session_state["detail_selected_ticker"]` (not the full display label).
- Uses `index=` on `st.selectbox` — no `key=` — to bypass Streamlit's options-list validation at widget init time.
- Full display labels include return % which changes when the date range changes; storing only the ticker prevents stale-label exceptions.

Index membership badges: HTML `<span>` pills rendered via `st.markdown(unsafe_allow_html=True)`. Data comes from `fetch_index_overlap(db_url)` — already cached, zero extra DB calls.

### `src/dashboard/index_overlap.py`

| Function | Signature | Purpose |
|----------|-----------|---------|
| `render_index_overlap_tab` | `(db_url: str) -> None` | Full Index Overlap tab: headline counts, cross-membership bar chart, per-bucket symbol tables |

Seven membership buckets (all mutual-exclusion combinations of S&P 500 / NASDAQ-100 / Dow 30). Each bucket has a label, colour, count, and a filtered symbol DataFrame. Displayed as a horizontal Plotly bar chart sorted by the fixed bucket order, followed by expandable `st.dataframe` per bucket. Uses `fetch_index_overlap` (1-hour cache).

### `src/services/constituent_sync.py`

| Method | Notes |
|--------|-------|
| `ensure_schema()` | Idempotent `ALTER TABLE ADD COLUMN IF NOT EXISTS`; always call before sync or dry-run |
| `fetch_remote(index_name)` | Returns `list[tuple[str, str]]` (symbol, name) |
| `fetch_current_active(index_name)` | Returns `set[str]` |
| `sync_index(index_name)` | Full sync for one index; returns `SyncResult` |
| `sync_all()` | Syncs sp500, nasdaq100, dow30; returns `list[SyncResult]` |
| `dry_run_index(index_name)` | Read-only diff; returns `SyncResult` |
| `dry_run_all()` | Read-only diff for all three; returns `list[SyncResult]` |

Wikipedia URLs (constituent table is identified by `id="constituents"` on each page):
- sp500: `https://en.wikipedia.org/wiki/List_of_S%26P_500_companies`
- nasdaq100: `https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies`
- dow30: `https://en.wikipedia.org/wiki/List_of_Dow_Jones_Industrial_Average_companies`

Symbol/name column names vary across pages. Resolved by case-insensitive
alias match: symbol from {`Symbol`, `Ticker`}, name from {`Security`,
`Company`, `Name`}. Class-share dot symbols (BRK.B, BF.B) are normalized
to hyphen form (BRK-B, BF-B) to match Marketstack/Yahoo Finance.

### `src/services/sector_classifier.py`

| Symbol | Notes |
|--------|-------|
| `GICS_SECTORS` | `list[str]` of 11 valid GICS sector strings |
| `ensure_sectors(conn, new_symbols, api_key)` | Tier 1: static file; Tier 2: Claude API. Returns count classified |
| `classify_via_api(symbols, api_key)` | Direct Claude API call; only used if static file misses |

Static file path: `data/gics_sectors.json` — `{symbol: gics_sector}` flat mapping.

### `src/db/repositories.py`

| Function | Notes |
|----------|-------|
| `upsert_asset(conn, asset_row: dict)` | ON CONFLICT preserves existing `gics_sector` if new value is NULL |
| `upsert_daily_bars(conn, bars: list[dict])` | `executemany`; only updates rows where any OHLCV field is `DISTINCT FROM` existing |
| `fetch_sp500_symbols(conn)` | `WHERE is_active IS NOT FALSE` |
| `fetch_nasdaq100_symbols(conn)` | `WHERE is_active IS NOT FALSE` |
| `fetch_dow30_symbols(conn)` | `WHERE is_active IS NOT FALSE` |
| `fetch_ohlcv(conn, symbol, date_from, date_to)` | Returns DataFrame: date, open, high, low, close, volume |
| `log_nl_query(db_url, *, question, generated_sql=None, status, ...)` | Synchronous best-effort INSERT into `nl_queries`. Uses primary `db_url` (the readonly role has no INSERT). Connect timeout 3s. Swallows all exceptions (audit logging must never break the UI). |
| `log_usage_event(db_url, *, session_id, event_type, from_tab=None, to_tab=None, user_agent=None, is_mobile=None, ip=None, source=None)` | **Fire-and-forget** — spawns a daemon thread to do the DB write so the UI returns in microseconds. The actual blocking write lives in `_log_usage_event_sync`. |
| `_ensure_usage_events_table(conn)` | Idempotent `CREATE TABLE IF NOT EXISTS usage_events …` + indices, and `ADD COLUMN IF NOT EXISTS` for `ip` / `source`; gives up after a 3s lock wait and tries again on the next event. Module-level flag `_USAGE_EVENTS_ENSURED` skips the no-op DDL after first success per Python process. |

### `src/marketdata/client.py`

| Method | Notes |
|--------|-------|
| `fetch_daily(symbol, days=1000)` | Fetches most recent N trading days; paginates |
| `fetch_daily_range(symbol, date_from, date_to)` | Explicit date range; paginates; returns sorted oldest→newest |
| `load_payload_from_file(path)` | Load a saved Marketstack JSON response from disk |

Exchange hardcoded to `NASDAQ` in `fetch_daily`. `fetch_daily_range` accepts `exchange` param (default `NASDAQ`).

---

## CLI Commands

```bash
# Daily update (constituent sync + price fetch for all active symbols)
python -m src.main
python -m src.main --skip-sync          # skip constituent sync step

# Standalone constituent sync
python -m src.sync_constituents
python -m src.sync_constituents --dry-run
python -m src.sync_constituents --skip-sector

# Historical backfill (one-time)
python -m src.backfill.backfill_10y
python -m src.backfill.backfill_10y --years 5

# Split repair (no Marketstack calls)
python -m src.fix_splits                # dry run: symbols + row counts
python -m src.fix_splits --symbol SNDK  # one symbol
python -m src.fix_splits --apply        # write

# Sector management
python -m src.load_sectors              # apply gics_sectors.json → DB
python -m src.load_sectors --check      # report symbols missing sectors
python -m src.load_sectors --export     # dump DB sectors → gics_sectors.json
python -m src.load_sectors --from-wikipedia  # fill NULL sectors from the S&P 500 page's GICS column (free; weekly in GHA)

# Ask AI maintenance
python -m src.ai.recap --dry-run        # print the latest-day recap without storing it
python -m src.ai.recap --force          # rewrite the stored recap
python -m src.ai.suggest_templates      # draft templates from the question log → template_suggestions.md (git-ignored)

# Local research mode
python -m src.ai.eval_router --research # router accuracy + latency on local_model (free); --claude uses anthropic_model (billed)
python -m src.research.smoke "Why did NVDA fall last week?"   # one research run: trail, agents, cost (billed)
python -m src.research.suite --list     # FAANG + NVDA scenarios: recorded or missing
python -m src.research.suite --record   # record missing scenarios live (billed); --force --only NAME to redo one
python -m src.research.suite --replay   # replay every cassette (free), check it, write tests/cassettes/research/REPORT.md

# Dashboard: asks for a launch mode (Enter = recorded), creates .venv, installs
# packages, checks Ollama and the model when a local model is in use (Ollama itself
# starts on the first everyday question; src/ai/local_server.py), starts Streamlit headless,
# warms it up (src/dashboard/warmup.py) and only then opens the browser
./start.sh
./start.sh --mode live --port 8502 --no-browser
```

---

## Caching Architecture

### `@st.cache_data` (cross-session, Streamlit-managed)
- `fetch_available_date_bounds`, `fetch_previous_trading_day`: TTL = 1 hour (the header's "Prices as of" line comes from it)
- `fetch_index_overlap`: TTL = 3600 seconds — constituent membership is stable between daily syncs; shared across all browser sessions

### Session-level LRU (per browser tab, stored in `st.session_state`)
Two separate `OrderedDict` caches in `src/dashboard/data.py`, evicted by LRU:

| Cache | Key | Max entries |
|-------|-----|-------------|
| `treemap_cache` | `(db_url, index_key, date_from_iso, date_to_iso)` | 24 |
| `ohlcv_cache` | `(symbol, date_from_iso, date_to_iso)` | 20 |

Stats (`treemap_cache_hits`, `treemap_cache_misses`) are tracked in session_state.  
Both caches are cleared together by the "Clear cached results" button in the developer-mode sidebar.

### LLM decision caches (process-wide, `src/ai/cache.py`)
Three module-level `TTLCache` instances (12h TTL, 200 entries each) — survive Streamlit reruns within the same worker process; lost on process restart:

| Cache | Stores | Purpose |
|-------|--------|---------|
| `_ROUTE_CACHE` | `RouteCacheEntry(kind, name, params)` | Skip a router-Claude call on repeat questions |
| `_AI_SQL_CACHE` | Generated SQL string | Skip an AI-SQL-generator call on repeat questions |
| `_NARRATE_CACHE` (in `narrate.py`) | `(answer, follow-up questions)` | Skip a narrate-Claude call when the same question has the same result rows |

All keys fold `PROMPT_VERSION` + `model_id` + `last_ticker` + `transcript_hash` + `normalised_question` so:
- Different conversations don't collide on identical follow-ups (e.g. "their names" after different sets of symbols).
- Bumping `PROMPT_VERSION` invalidates every stale entry on the next deploy. The history is documented inline in `cache.py`. Bumping is essentially the only way to flush after a prompt or template edit, and it costs one character.
- In research mode the route key gets a `research::` prefix (kind `"research"` is a valid entry) and the narrate key adds `|research`, so research decisions never mix with the public app's entries. Without research mode the keys are unchanged.
- The research `company_headlines` tool has its own 12h cache (`_HEADLINE_CACHE` in `src/research/tools.py`) keyed by (symbol, trading day).

The dashboard's developer-only "Clear AI cache" button on the Ask AI tab calls `clear_all()` to wipe all three.

---

## Streamlit Fragment Boundaries

Two functions are decorated with `@st.fragment`:

### `render_sector_synopsis` (`sector_synopsis.py`)
- Bar clicks (`on_select="rerun"`) trigger a **fragment rerun only**.
- The active tab and sector selectbox (outside the fragment) are unaffected.
- The sector selectbox is intentionally **outside** the fragment so changing sector triggers a full rerun to re-slice `df`.

### `render_stock_detail` (`stock_detail.py`)
- Symbol and indicator changes trigger a **fragment rerun only**.
- The active tab is never reset by symbol changes or chart interactions.
- Uses `index=` (no `key=`) on the symbol selectbox to avoid Streamlit's options-list validation firing before the stale label can be corrected.

Fragment parameters are passed by the full-page render and are frozen for the lifetime of each fragment rerun (they come from the last full render's arguments).

---

## Known Behavioral Constraints

1. **Treemap drill-down state is ephemeral.** Plotly stores drill-down navigation client-side only. Any Streamlit rerun (e.g., changing the index or time range) resets the treemap to its root view.

2. **`on_select` does not fire on treemap clicks.** Treemap clicks are consumed as Plotly drill-down navigation events, not selection events. `on_select="rerun"` is only effective on non-treemap chart types (e.g., bar, scatter).

3. **`is_active IS NOT FALSE` vs `= TRUE`.** All active-constituent filters use `IS NOT FALSE` to handle legacy NULL rows predating the `is_active` column. Do not change to `= TRUE`.

4. **Bar upsert is conditional.** `upsert_daily_bars` only writes when at least one OHLCV field has changed (`IS DISTINCT FROM`). This avoids unnecessary write amplification on re-runs. The importer first drops filler rows (`_is_real_bar`): Marketstack can send rows for market holidays with the previous close and no volume, and storing them makes the holiday the latest day and empties the heatmap.

5. **`gics_sector` is preserved on asset upsert.** `COALESCE(EXCLUDED.gics_sector, public.assets.gics_sector)` ensures that fetching new price data never clears a previously classified sector.

6. **Max 1000 bars per Marketstack request.** `DailyBarImporter._MAX_DAYS_PER_REQUEST = 1000`. Backfill uses chunked date-range requests (900 days per chunk) to stay within this limit.

7. **Backfill skips symbols already covered.** If `earliest_day(symbol) <= target_start`, the symbol is skipped entirely.

8. **`ensure_schema()` must be called before any sync or dry-run.** Constituent queries use `is_active IS NOT FALSE`, which fails if the column doesn't exist yet.

9. **Tabs are lazy `st.tabs`.** `st.tabs(..., key="active_tab", on_change=...)` keeps the selected tab across reruns and exposes `.open`; only the open tab's code runs. (Older Streamlit reset `st.tabs` on every rerun, which is why the app once used buttons.)

10. **The time range is plain session state, not widget state.** `range_preset` / `custom_range` are set by the dropdown's on_change and the Custom dialog, then resolved and clamped every run (`_resolve_range`). No widget owns them, so the dialog can write them directly; the dropdown's own key (`range_choice`) is only written before it renders or in callbacks.

11. **CSV export is rate-limited to 3 calendar months.** Both the Heatmap and Stock Detail download buttons are disabled when `date_to > date_from + 3 calendar months`. The check is calendar-month-aware (not a flat 90-day count): `_exceeds_three_months(d_from, d_to)` in `heatmap.py` and `stock_detail.py`.

12. **AI-generated SQL runs ONLY on the readonly role.** `db_url_readonly` is a separate Postgres role (`atlas_reader`) with `SELECT`-only privileges. `execute_safe()` sets `statement_timeout=15000ms` per-connection and `SET TRANSACTION READ ONLY` per query. Audit log writes use `db_url` (the primary role) because the readonly role has no INSERT privilege.

13. **SQL validation uses sqlglot, not regex.** `validate_sql` parses the AST and walks every node, rejecting any non-SELECT/WITH/UNION/INTERSECT/EXCEPT statement type *anywhere in the tree* (catches DML embedded in CTEs, e.g., `WITH d AS (DELETE FROM x RETURNING *) SELECT ...`), plus a deny-list of forbidden function names (`pg_read_file`, `pg_sleep`, `dblink`, `pg_terminate_backend`, …). Multi-statement input (semicolon-separated) is rejected before parsing.

14. **System prompts are cached via `cache_control: ephemeral`.** The NL-to-SQL system prompt is ~7.5k chars (≈ 2-3k tokens); caching drops repeat-call cost to ~10% of cold cost within a 5-minute window. The user question is passed in the `messages` array — never interpolated into the system prompt — so the cache prefix stays byte-identical across calls.

15. **Templates are the primary path; AI-SQL is the fallback.** Operators should grow the registry in `src/ai/query_templates.py` rather than relying on the model writing SQL. The model never sees template SQL bodies — its job in the template path is intent classification + parameter extraction only. Numeric params are inlined into SQL only after a strict type+range check; string/date params are bound by psycopg.

16. **A template's parameter surface is its safety contract.** Adding a new param: declare a `ParamSpec` with `choices` (allowlist) for enums, `min`/`max` for numerics, or `pattern` for strings. The `render()` helper rejects anything outside the spec before any SQL is sent to the DB.

17. **The Ask AI tab caches LLM decisions, never DB results.** Three LRU+TTL caches in `src/ai/cache.py` (route, ai_sql, narrate). Keys fold `PROMPT_VERSION` so a one-character bump invalidates every stale entry on the next deploy — far more robust than manual cache clears. Templates re-execute against current DB state every time. Errors are not cached.

18. **Filter `daily_bars.ts` directly — never wrap it in a function inside WHERE.** Postgres can only prune by date when `ts` appears unwrapped in the WHERE clause. `WHERE (ts AT TIME ZONE 'UTC')::date >= …` disables pruning and turns a 90ms query into a 5+ second full-table scan. Use `WHERE ts >= NOW() - INTERVAL '30 days'` instead. The schema docstring in `nl_to_sql.py` calls this out for the LLM as well.

19. **Hide Streamlit's "Ask Google" / "Ask ChatGPT" helper anchors.** Streamlit 1.31+ injects them next to `st.error` / `st.exception` widgets. They surface internal SQL/error text to third-party AI tools. Global CSS in `app.py` hides any anchor with `href*="google.com/search"`, `chatgpt.com/?q="`, or `chat.openai.com/?q="`. The native "Copy" button is preserved.

20. **`log_usage_event` is fire-and-forget.** The DB write happens on a daemon thread so the on_click handler returns in microseconds. Daemon threads die with the process, so an event in flight when the worker exits is lost — acceptable for low-volume lifecycle events. `log_nl_query` stays synchronous because the LLM call dominates that path's latency anyway. The `?warmup=1` run from `start.sh` (`src/dashboard/warmup.py`) is not logged as a `session_load`. The `session_load` row carries the visitor's IP (only when `client_ip_header` is set) and the link's `?ref=` tag (`src/dashboard/visitors.py`); the app then drops the tag from the address bar so a bookmark or shared link doesn't carry it to later visits.

21. **`PROMPT_VERSION` history is the changelog for prompt-affecting edits.** Every time prompts in `nl_to_sql.py`, `narrate.py`, or templates in `query_templates.py` change in a way that affects model output, bump `PROMPT_VERSION` in `cache.py` and add a one-line history entry. This invalidates stale cached entries deterministically — no operator action needed.

22. **Ask AI has question limits.** `_check_limits()` in `ask.py` allows 20 questions per browser session per rolling hour and 300 per server process per day (in-memory; resets on restart). Example chips and follow-up buttons count too. The limits cap Anthropic spend on the public app; raise them in the constants if traffic grows.

23. **The market recap is written by the daily job, not the app.** Visitors read the stored row; no page view makes an AI call. Its numbers are equal-weighted averages of member stocks, and the prompt forbids calling them index returns, giving reasons, predicting or advising.

24. **Splits are rescaled locally, never refetched.** Bars stored before a split keep old-scale `adj_*` values (Marketstack only adjusts what it serves after the split), so the importer rescales them when a new split bar arrives (`split_adjuster`). Don't fix this by refetching history: the Marketstack plan bills one request per symbol. Only factors ≥1.5× (or ≤1/1.5×) are handled; smaller spin-off factors stay as Marketstack sent them. Raw `open/high/low/close` (used by the Stock Detail candlestick) are never touched. If a split is missed (e.g. Marketstack adds the factor to an already-stored bar), run `python -m src.fix_splits`.

25. **Research mode is off by default; the local model is local-only.** `local_model` goes only in a local `configuration.json`. `research_agents` can also be set in the server's settings (`RESEARCH_AGENTS`), which turns on Deep research for visitors: `claude-agent-sdk` is in `requirements.txt`, but `src.research` is imported only when research mode is on. Live research runs have three limits in `src/dashboard/research_limits.py` (`ResearchLimits`, one per process, in memory; replays don't count): `research_visitor_limit` per visitor per day (default 3), `research_daily_limit` per server per day (default 10) and `research_max_concurrent` at once (default 2). A refused run counts toward none of them, and `finish()` runs in a `finally` so a visitor who leaves mid-run frees the slot. These sit on top of the per-question `research_budget_usd` and the per-session hourly limit. A visitor is the IP in the header named by `client_ip_header` (IPv6 by its /64), else the browser session. Only set `client_ip_header` when visitors can reach the app through the proxy that sets it alone, since otherwise anyone can send the header; the self-hosted app listens on 127.0.0.1 behind Caddy for this reason. The research counts are never saved; the usage log keeps each session's address in `usage_events.ip`. With both settings unset, Ask AI behaves as before. `start.sh` sets them per run through `MARKET_ATLAS_MODE` (see *Launch modes* under Configuration); nothing deployed sets that variable.

26. **Research hints never touch the cached system prompts.** The router's `RESEARCH_HINT` and narrate's `RESEARCH_FOLLOWUP_HINT` go at the start of the *user* message, so `SYSTEM_PROMPT` stays byte-identical, and no `PROMPT_VERSION` bump is needed. `parse_routing_response(allow_research=True)` is the only way to get `RoutingResearch`; `narrate.parse_response(allow_why=True)` lets "why" follow-ups through but still blocks advice.

27. **The local client never sends the Anthropic key.** Any `base_url` other than Anthropic's puts `AIClient` in local mode, which:
    - sends a placeholder key;
    - sends the system prompt as plain text, without `cache_control`;
    - turns thinking off (`thinking: disabled`), because qwen otherwise returns only a thinking block;
    - waits at least 120 s;
    - reports `stop_sequence` when Ollama strips a requested stop sequence but says `end_turn`.

    The router also accepts a bare `{...}` from a local model (qwen sometimes drops the opening `<json>`). Ollama is started only when needed: the first local call that can't connect runs `local_server.ensure_running()`, which starts `ollama serve` for a localhost URL (if installed), retries once, and stops that server when the process exits (`atexit`; its PID goes to `~/.cache/market-atlas/ollama.pid` so `start.sh` can stop it if the app is killed). A server that was already running is used and never stopped. If it can't be started, the tab says why; it never falls back to Claude.

28. **Research runs are isolated and capped.** `build_options` keeps the owner's `~/.claude` out of a run:
    - The only built-ins are `Agent`, `WebSearch` and `WebFetch`, plus the in-process `market` tools. There's no Bash, Read, Write or Edit.
    - `setting_sources=[]`, no skills, `strict_mcp_config` and `permission_mode="dontAsk"`.
    - It has its own `CLAUDE_CONFIG_DIR` and `cwd` under `~/.cache/market-atlas/research`.

    Caps:
    - 5 subagent runs per question, the last one kept for the fact-checker: a `PreToolUse` hook on `Agent|Task` (`AgentRunCap`) denies a 5th researcher or a 6th run and tells the lead to draft with what it has. A run the CLI rejects before it starts (its 4-at-once limit; no `task_started` for it) is refunded and shows as "not started".
    - 4 at a time, depth 1.
    - `max_turns`: 20 for the lead, 12 for each researcher, 8 for the fact-checker.
    - `max_budget_usd`.

    `run_research` never raises. A failure comes back as `status="error"` with an empty answer. A budget or turn-limit stop keeps the lead's last text and shows a warning.

29. **Research data tools read through the readonly role.** `daily_moves`, `market_context`, `company_headlines` and `query_market_data` all run `execute_safe` on `db_url_readonly`. `company_headlines` is capped at 4 Marketaux requests per question. `query_market_data` reuses the everyday chain (route → template or generated SQL → `validate_sql`); it fetches up to 200 rows and shows the agent 50.

30. **Subagents run in the foreground.** The bundled CLI starts subagents in the background by default, so an `Agent` call would return an "Async agent launched" stub and the report would arrive later as a task notification. The cap hook's allow decision returns `updatedInput` with `run_in_background: false`. The run loop still handles the background case: it skips the stub, settles agents from `TaskStarted` / `TaskNotification` / `TaskUpdated` messages, and sums turns and takes the largest cost across several `ResultMessage`s (`result.segments`). `fact_checked` is set only when a fact-checker run actually finished.

31. **Replay never goes live.** With `replay_dir` set, `run_research` reads the question's cassette and feeds its messages through the same loop. It restores the tool records and the cap counters, and calls neither the SDK, the database nor Marketaux. A missing cassette is `status="error"` with the record command; it never falls back to a live run. A cassette is a transcript, so after changing a prompt, agent, tool or the data, re-record.

---

## AI Layer

Claude integration is organized under `src/ai/`:

- `client.py` — `AIClient` wrapping the Anthropic Messages API via `httpx`. Supports prompt caching via `cacheable_system=True` (marks the system block with `cache_control={"type": "ephemeral"}`). Returns `AIResponse` with input/output/cache token counts. With a `base_url` other than Anthropic's it talks to a local Ollama server instead (constraint 27); `label` adds "(local)", and `check_local_model(url, model)` checks the server and the model before use; with the server down but startable it checks the model on disk and starts nothing.
- `query_templates.py` — registry of **pre-approved parameterized SQL templates** (the Ask AI tab primary path). Each `QueryTemplate` declares a `name`, `description`, `sql` (with psycopg `%(name)s` placeholders for strings/dates and `{name}` placeholders for ints/floats), a typed `ParamSpec` per param (allowlist for sectors / indices, min/max for numerics, regex for symbols), and 1-3 NL examples. `render(template_name, params)` validates every param then returns `(sql, bound_params)`. Module import runs every template through sqlglot to catch authoring bugs at startup.
- `intent_router.py` — single Claude call that maps a question to either a template name + extracted params, or `null` (no match). The model **never sees the SQL bodies of templates** — only their names, descriptions, and NL examples. Output is JSON wrapped in `<json>...</json>` tags. Accepts `recent_turns` for multi-turn context. With `research=True` (local research mode) a hint lets it answer `{"template": null, "research": true}`, which returns `RoutingResearch`.
- `nl_to_sql.py` — free-form NL→SQL **fallback** generator (used only when the router returns `null`). Holds the system prompt with schema DDL + 11-sector GICS enum + few-shot examples including a CANNOT_ANSWER refusal (sentence-cased, sentence-terminated).
- `narrate.py` — `summarize(client, question, columns, rows, last_ticker=None, recent_turns=None) -> (answer, tokens, followups)`: a short Haiku call that turns SQL result rows into a 1-2 sentence answer in stock context, plus 2-3 suggested follow-up questions (answerable from price/volume/sector/index data only), returned as `<answer>` / `<followups>` and parsed by `parse_response()`. Cached on `(question, columns, rows-hash, last_ticker, transcript_hash)`. The system prompt also instructs the narrator to optionally append a "See the **Stock Detail** tab for the full chart." pointer when another tab would show meaningfully more. With `research=True` the follow-ups may be "why" questions (advice is still dropped).
- `recap.py` — daily market recap. `compute_facts(conn)` gets each constituent's latest-day return, close and volume vs its 20-day average in one query; `summarize_rows()` turns them into breadth, equal-weighted averages by index and sector, top/bottom 5 and volume spikes; `write_recap()` has Haiku write 2-3 sentences from those facts only; `run()` stores them in `market_recaps`. Called by `src/main.py` after each update. `FACTS_AS_OF_SQL` + `as_of_params(day)` give the same facts for a past day (used by the research `market_context` tool); `_FACTS_SQL` itself is unchanged.
- `eval_router.py` — CLI that sends every template's `nl_examples`, the example chips, held-out paraphrases and (with `--research`) "why" questions through the router, then prints accuracy, format/param errors and latency per group. Local model by default (free); `--claude` uses `anthropic_model` (billed).
- `suggest_templates.py` — CLI for growing the template registry. Pulls questions from `nl_queries` that no template answered, re-routes them through the current router to drop ones already covered, then has Claude group the rest and draft `QueryTemplate` code into `template_suggestions.md`. Drafts are for review only; nothing is applied automatically.
- `memory.py` — `ConversationTurn` dataclass + `format_transcript()` and `transcript_hash()` helpers. The Ask AI tab keeps a sliding window of `MAX_TURNS=3` recent turns (each = `{question, top_symbols, summary}`) in `st.session_state.ask_recent_turns`; the transcript is injected into router / nl_to_sql / narrate prompts so referential follow-ups like "their names" resolve when `last_ticker` alone isn't enough.
- `cache.py` — process-wide LRU+TTL cache (12h TTL, 200 entries each) for two surfaces: (a) the router's decision (`{template, params}` or `miss`) and (b) the AI-SQL generator's output SQL. Keys fold `PROMPT_VERSION` + `model_id` + `last_ticker` + `transcript_hash` + `normalised_question`. Repeat questions skip the API call entirely; cached entries log `input_tokens=0` so audit reports show free queries clearly. The cache holds *only* the LLM's decision — actual SQL still runs against current DB state every time. **Bumping `PROMPT_VERSION` invalidates every stale entry on the next deploy without a manual cache clear** — a one-character change is enough.

The Ask AI tab orchestrator (`src/dashboard/ask.py::_run_query`):

1. **Route** — `intent_router.route(client, question, last_ticker=..., recent_turns=...)` → `RoutedTemplate` or `RoutingMiss`. Cache lookup happens first via `lookup_route`.
2. **Template path** (`RoutedTemplate`):
   a. `query_templates.render(name, params)` validates params, returns `(sql, bound_params)`.
   b. `execute_safe(db_url_readonly, sql, bound_params=...)` runs on the readonly role.
   c. `log_nl_query(..., path='template', template_name=..., template_params=...)`.
   d. `_attach_narrative(...)` calls `narrate.summarize(...)` for the 1-line summary and follow-up questions.
3. **AI-SQL fallback** (`RoutingMiss`):
   a. `lookup_ai_sql` then `generate_sql(client, question, last_ticker=..., recent_turns=...)` (raises `CannotAnswerError` / `GenerationError`).
   b. `validate_sql(sql)` (sqlglot — raises `UnsafeSQLError`).
   c. `execute_safe(db_url_readonly, sql)`.
   d. `log_nl_query(..., path='ai_sql')`. Token counts include the router's tokens plus the generator's.
   e. `_attach_narrative(...)`.

Multi-turn memory bookkeeping in `render_ask_tab`:
- `st.session_state.ask_last_ticker` — single-ticker anchor for follow-ups like "what about volume?"
- `st.session_state.ask_recent_turns` — sliding window of `ConversationTurn` (capped at `MAX_TURNS=3`)
- Both reset by the **Clear history** button.

Adding a new template:
- Append a `QueryTemplate(...)` to `TEMPLATES` in `query_templates.py`.
- Numeric params get `{name}` placeholders (inlined after type+range check).
- String/date params get `%(name)s` placeholders (psycopg-bound).
- Provide 1-3 `nl_examples` — those are the router's primary signal.
- The `_check_template` self-check at module import will refuse to start if any `{placeholder}` or `%(placeholder)s` is undeclared.

Future AI features will reuse `AIClient` and add their own modules under `src/ai/`.

---

## Local Research Mode

This mode is for the owner's machine only (constraint 25). `app.py::_ask_ai_setup(cfg, db_url_readonly)` returns `(ai_client, research, problem)`:
- **`local_model` set:** `AIClient(model=local_model, base_url=local_model_url)` runs the router, AI-SQL and narration on Ollama. `check_local_model()` turns "server down" and "model not pulled" into a message for the tab.
- **`research_agents` on:** given an Anthropic key, the readonly role and an installed SDK, `research` is a `ResearchConfig`. Without the SDK, `problem` says to install `requirements-research.txt`.

**When a question goes to research** (`ask.py`):
- `looks_like_why(question)` matches;
- the **Deep research** toggle is on;
- the "Ask the research team instead" button is clicked; or
- the router returns `{"template": null, "research": true}`.

Everyday questions don't count toward the question limits when the client is local; research questions always do.

**Agents** (`src/research/agents.py`; the specialists run on Sonnet 5.5 at effort `medium`):

| Agent | Turns | Tools | Job |
|---|---|---|---|
| lead (main agent) | 20 | `Agent`, `WebSearch`, `WebFetch`, `market` tools | Get the numbers, brief researchers with exact dates, draft, run the fact-checker once, fix what it flags |
| `company-researcher` (one per stock) | 12 | WebSearch, WebFetch, `company_headlines` | Earnings, guidance, analyst actions, product/legal news around the dates |
| `macro-researcher` (0–1) | 12 | WebSearch, WebFetch | Economic data, Fed, yields, oil, sector-wide news |
| `fact-checker` (1) | 8 | WebFetch, `daily_moves`, `market_context` | Re-open cited pages; check dates and numbers against the data |

The lead model is `research_model` (Sonnet 5.5 by default; Opus 5.5 also works). The lead's answer:
- gives each reason a confidence level: strong, moderate or weak;
- says whether the move was market-wide, sector-wide or specific to the stock;
- describes equal-weighted averages, never as index returns;
- gives sources as links;
- never makes buy/sell calls or gives price targets.

An answer whose fact-check didn't finish carries "_Not fact-checked._".

**Data tools** (`src/research/tools.py`, in-process MCP server `market`; handlers run sync code via `asyncio.to_thread`; each call is recorded as a `ToolRecord` for the UI):

| Tool | Source |
|---|---|
| `daily_moves(symbol, start, end)` | `DAILY_MOVES_SQL` (shared with `data.py::fetch_daily_moves`); ≤400 calendar days; ranges over 45 days list only the 15 largest moves |
| `market_context(date, symbol?)` | `recap.FACTS_AS_OF_SQL` + `summarize_rows`: breadth, sector/index equal-weighted averages, the stock's rank, volume vs 20-day average, stored recap |
| `company_headlines(symbol, date)` | Marketaux, between the previous close and that close (`trading_days.close_time`); needs `marketaux_token` |
| `query_market_data(question)` | The everyday chain on the Ask AI client |

**Orchestration** (`src/research/orchestrator.py`):
- `run_research()` streams messages from `claude_agent_sdk.query` and collects a `ResearchResult` with:
  - the answer and status (`success` / `budget` / `max_turns` / `error`) and the session id;
  - cost, tokens per model and turns;
  - the agents with their reports, searches, pages and tool records.
- `run_research_sync()` wraps it for Streamlit.
- Follow-ups resume the same session (`ask_research_session`), and **Clear history** drops it.
- `daily_moves` prints two returns, each naming both closes: one from the close before the start day, one from the start day's own close. (A single "return over these days" once led the lead to pair the wrong start price with the percentage.)

**Recorded runs** (`src/research/cassettes.py`, `src/research/suite.py`):
- `ResearchConfig.record_dir` saves each live run to `tests/cassettes/research/<slug>.<sha1[:8]>.json`, named from the normalised question. A cassette holds every SDK message with its arrival time, the `ToolRecord`s, the cap counters and a result summary.
- `ResearchConfig.replay_dir` replays a cassette; `replay_speed` paces it (0 = instant, 1 = as recorded; the dashboard uses 4).
- Dashboard: the **Use recorded runs** toggle (`ask_use_recordings`, next to Deep research) switches the tab's `ResearchConfig` to replay and lists every cassette's question as a button. Replays skip the question limits and `log_research`, and never set `ask_research_session`. `research_replay` starts it on; with no API key it stays on. `research_record` saves live runs. The caption reads "replay of the <date> run".
- `ask_research._list_sources` turns bare URLs (the Sources block) into a list, one per line.
- `suite.py` holds six FAANG + NVDA scenarios (one stock over a week, a single-day stock-specific drop, a surge on a broad up day, a two-stock comparison, a three-stock month, a five-stock question that must hit the cap). Each run is checked: finished, cap held, fact-checked, answer format, confidence labels, linked sources, no advice, team size, and per-scenario cap and scope.

Full data-flow write-up and diagram: [docs/research-mode.md](docs/research-mode.md).

---

## GICS Sectors (valid values for `assets.gics_sector`)

```
Communication Services
Consumer Discretionary
Consumer Staples
Energy
Financials
Health Care
Industrials
Information Technology
Materials
Real Estate
Utilities
```

Any value not in this list is rejected by `apply_sectors()` in `src/load_sectors.py`.

---

## Index Universe Keys

| UI Label  | `index_key` | Constituent table             |
|-----------|-------------|-------------------------------|
| S&P 500   | `sp500`     | `public.sp500_constituents`   |
| NASDAQ-100| `nasdaq100` | `public.nasdaq100_constituents`|
| Dow 30    | `dow30`     | `public.dow30_constituents`   |
| All       | `all`       | union of all three (deduped)  |

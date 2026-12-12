---
type: Architecture
title: "Ask AI research mode: how data flows through the system"
description: "How a question moves through the local everyday path or the Claude research team: gate, agents, market tools, guardrails, memory, delivery, recorded runs and the FAANG + NVDA test suite."
resource: ../src/research/orchestrator.py
tags: [ask-ai, research-mode, agents, data-flow, local-only]
audience: owner
status: active
timestamp: "2026-12-11T20:10:00Z"
---

# Ask AI research mode: how data flows through the system

Research mode extends the Ask AI tab. Locally, everyday data questions
can run on a local model through Ollama. Questions about *why* something
moved go to a small team of Claude agents with web search. The hosted app
at marketatlas.fyi turns on the research team (the **Deep research**
switch at the top of the tab) only with `research_agents` on in its
settings; live runs are then capped at `research_visitor_limit` a day per
visitor (default 3), `research_daily_limit` a day across all visitors
(default 10) and `research_max_concurrent` at once (default 2). The local
model is never used there.

![System design](architecture/research-mode-architecture-16x9.png)

The diagram's source is [`architecture/research-mode-architecture.html`](architecture/research-mode-architecture.html).
Rebuild the PNG with `python docs/architecture/render.py`.

Contents:

1. [The two paths](#1-the-two-paths)
2. [Everyday path, step by step](#2-everyday-path-step-by-step)
3. [Research path, step by step](#3-research-path-step-by-step)
4. [The market tools](#4-the-market-tools)
5. [Guardrails and caps](#5-guardrails-and-caps)
6. [Memory, caching and logging](#6-memory-caching-and-logging)
7. [What the user sees](#7-what-the-user-sees)
8. [Recording and replaying runs (cassettes)](#8-recording-and-replaying-runs-cassettes)
9. [The FAANG + NVDA test suite](#9-the-faang--nvda-test-suite)
10. [Configuration](#10-configuration)
11. [Cost and time](#11-cost-and-time)
12. [Failure modes](#12-failure-modes)
13. [File map](#13-file-map)

---

## 1. The two paths

```mermaid
flowchart LR
    Q[Question on the Ask AI tab] --> G{research gate}
    G -- "why / what drove,<br>Deep research toggle,<br>'ask the team' button" --> L
    G -- otherwise --> R[local router<br>qwen3.8:27b]
    R -- "template / SQL" --> E[everyday chain] --> A1[one-line answer,<br>chart, table]
    R -- "needs research" --> L[lead agent<br>Sonnet 5.5]
    L --> C[company-researcher ×1 per stock]
    L --> M[macro-researcher ×0–1]
    L --> F[fact-checker ×1]
    C & M & F --> L
    L --> A2[sourced answer,<br>data, research trail]
```

| | Everyday path | Research path |
|---|---|---|
| Example | "Top 5 NASDAQ-100 losers this week" | "Why did NVDA fall last week?" |
| Runs on | `qwen3.8:27b` through Ollama, on this Mac | Claude Agent SDK: a Sonnet 5.5 lead plus 2–5 specialist runs |
| Data | Neon Postgres, read-only role | The same database through the market tools, plus Marketaux and the web |
| Cost | $0 | About $0.10–0.40 per question so far; capped at $1.50 |
| Time | 2–8 s | 1–2 min |
| Counts toward question limits | No, when the client is local | Yes |

**The research gate** (`ask.py`, `ask_research.looks_like_why`) decides first, without a model. A question goes to research when any of these is true:

- it matches the "why" pattern: *why*, *what caused / drove / made*, *reason for / behind*, and similar;
- the **Deep research** toggle is on;
- the user clicked **Ask the research team instead** under an everyday answer;
- the local router answers `{"template": null, "research": true}`. It is told about that option only in research mode, through a hint at the start of the *user* message, so the cached system prompt stays byte-identical.

---

## 2. Everyday path, step by step

All of it runs on the local model. Nothing here calls Claude.

1. **Route.** `intent_router.route()` sends the question, the last ticker and up to 3 recent turns to the local model. The model sees each template's name, description and examples, never its SQL. It replies in JSON: a template name and parameters, or `null`.
   - qwen sometimes drops the opening `<json>` tag; for local clients only, `_wrap_bare_json` accepts a bare `{...}`.
2. **Template, or SQL fallback.**
   - **Template:** `query_templates.render()` checks every parameter against its `ParamSpec` (allowlists for sectors and indexes, ranges for numbers, a pattern for symbols) before any SQL exists. There are 11 templates.
   - **Fallback:** on a miss, `nl_to_sql.generate_sql()` has the local model write one SELECT, or refuse with CANNOT_ANSWER.
3. **Validate.** `readonly.validate_sql()` parses the SQL with sqlglot. It rejects:
   - more than one statement;
   - any non-SELECT node anywhere in the tree, including DML inside a CTE;
   - denied functions such as `pg_sleep`, `pg_read_file` and `dblink`.
4. **Execute.** `execute_safe()` runs the query on `db_url_readonly`, the `atlas_reader` role:
   - the role has SELECT grants only;
   - each query runs in a `READ ONLY` transaction;
   - there is a 15-second statement timeout.
5. **Narrate.** `narrate.summarize()` has the local model write a 1–2 sentence answer from the rows, plus 2–3 follow-up questions. In research mode, follow-ups may be "why" questions; advice is still dropped.
6. **Show and log.** The answer, a chart (`ask_charts.py`) with the table folded under it, and the follow-up buttons appear. A row goes to `nl_queries` with `path='template'` or `'ai_sql'`.

---

## 3. Research path, step by step

```mermaid
sequenceDiagram
    autonumber
    participant UI as Ask AI tab
    participant O as orchestrator.run_research
    participant L as lead (Sonnet 5.5)
    participant T as market tools (in-process MCP)
    participant DB as Neon (read-only role)
    participant S as specialists (Sonnet 5.5)
    participant W as web / Marketaux

    UI->>O: question, ResearchConfig, resume session?
    O->>L: query(prompt with today's date + latest close)
    L->>T: daily_moves, market_context
    T->>DB: DAILY_MOVES_SQL, FACTS_AS_OF_SQL
    DB-->>T: rows
    T-->>L: compact text (and a ToolRecord for the UI)
    L->>O: Agent(company-researcher, brief with exact dates)
    O->>O: PreToolUse cap hook: allow (run 1..5), force foreground
    par one per stock, plus macro if the move was broad
        L->>S: company-researcher / macro-researcher
        S->>W: WebSearch, WebFetch, company_headlines
        W-->>S: pages, headlines
        S-->>L: report with dated, linked findings
    end
    L->>L: draft the answer
    L->>S: fact-checker (draft + sources)
    S->>W: re-open cited pages
    S->>T: daily_moves / market_context for every figure
    S-->>L: list of problems, or "all checked"
    L-->>O: final answer (ResultMessage: cost, turns, session id)
    O-->>UI: ResearchResult (answer, agents, searches, pages, records, cost)
```

### 3.1 Setup (`orchestrator.build_options`)

Each run is isolated from the owner's own Claude setup:

- **Tools:** the only built-ins are `Agent`, `WebSearch` and `WebFetch`, plus the in-process `market` MCP server. There is no Bash, Read, Write or Edit.
- **No outside settings:** `setting_sources=[]`, no skills, `strict_mcp_config`, `permission_mode="dontAsk"`.
- **Own folders:** a separate `CLAUDE_CONFIG_DIR` and `cwd` under `~/.cache/market-atlas/research`.
- **Limits from the environment:** `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=1` and `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS=4`.
- **Budget:** `max_budget_usd` from `research_budget_usd`.
- **Turns:** `max_turns=20` for the lead; the agent definitions give 12 to each researcher and 8 to the fact-checker.

The lead's prompt carries today's date and the latest close in the database, so "last week" and "on Tuesday" resolve to real trading days.

### 3.2 The lead's playbook (`agents.py`)

1. **Numbers first.** Find which days actually moved with `daily_moves` and `market_context`, and compare the stock with its sector, its indexes and breadth.
2. **Send researchers with exact dates.** That means one company researcher per stock and a macro researcher only when the move was broad. Briefs name the two closes the move ran between. Researchers run in parallel.
3. **Draft from the numbers and the researchers' sourced findings.**
4. **Run the fact-checker once,** then fix what it flags. If the check didn't finish, the answer says *Not fact-checked.*

The answer format is:

- **What happened:** the move, from the tools.
- **Why:** each reason with a link and a confidence level:
  - **strong**: company or official news that day;
  - **moderate**: sector or macro news;
  - **weak**: no clear catalyst found.
- **Market-wide or stock-specific:** one sentence backed by `market_context`.
- **Sources:** linked.

Index figures from the tools are equal-weighted averages of member stocks: "the average S&P 500 stock fell 0.4%", never "the S&P 500 fell 0.4%". There are no buy/sell calls and no price targets.

### 3.3 The message loop (`run_research`)

`claude_agent_sdk.query()` streams SDK messages, and the loop turns them into a `ResearchResult` plus progress events.

| SDK message | What the loop does |
|---|---|
| `AssistantMessage` with `ToolUseBlock` `Agent` | Adds an agent entry (type, brief) and emits "company-researcher started: …" |
| `AssistantMessage` with `WebSearch` / `WebFetch` (from any agent, by `parent_tool_use_id`) | Records the search query or page domain under that agent |
| `UserMessage` with `ToolResultBlock` for an `Agent` call | Stores the agent's report and marks it done; an error result marks it refused or failed |
| `TaskStarted` / `TaskNotification` / `TaskUpdated` system messages | Maps the task to its Agent call; a terminal status (completed / failed / stopped) settles the agent |
| `ResultMessage` | Stores the answer, cost, turns, usage and session id; appended to `segments` |

`fact_checked` is true only when a fact-checker run actually finished. Each agent gets one "done" line, however many of the tool result, `TaskUpdated` and `TaskNotification` messages report its end.

**Background subagents.** The bundled CLI starts subagents in the background by default. The Agent call then returns an "Async agent launched" stub at once, and the real report arrives later as a task notification. Two things deal with that:

- the cap hook returns `updatedInput` with `run_in_background: false`, so subagents run in the foreground and their reports come back as tool results;
- the loop still handles the background case. It skips the stub and settles agents from task messages, so a CLI default change can't put stubs in the trail or mark the answer fact-checked early.

If a run still produces several `ResultMessage`s, cost is the largest cumulative figure and turns are summed.

---

## 4. The market tools

`src/research/tools.py` is an in-process MCP server named `market`.

- **Read-only:** every handler reads through `execute_safe` on `db_url_readonly`.
- **Safe to run in parallel:** tools are marked `readOnlyHint`, and the sync code runs through `asyncio.to_thread`.
- **Recorded:** every call becomes a `ToolRecord` (tool, args, kind, title, rows), which the answer uses to draw its tables and charts.

| Tool | Who calls it | Source | Returns |
|---|---|---|---|
| `daily_moves(symbol, start, end)` | lead, fact-checker | `DAILY_MOVES_SQL` (shared with `data.fetch_daily_moves`) | Close-to-close moves. Two returns, each naming both closes: from the close *before* the start day, and from the start day's own close. Ranges over 45 days list only the 15 largest moves. Max 400 days |
| `market_context(date, symbol?)` | lead, fact-checker | `recap.FACTS_AS_OF_SQL` + `summarize_rows` | Breadth, equal-weighted sector and index averages, top/bottom movers, volume spikes; for a symbol, its move, rank, sector gap and volume vs its 20-day average; the stored recap for that day |
| `company_headlines(symbol, date)` | company researcher | Marketaux, between the previous close and that close (4pm New York, `trading_days.close_time`) | Up to 3 headlines with sentiment. Max 4 requests per question, cached 12 h per (symbol, day) |
| `query_market_data(question)` | lead | The everyday chain (section 2) on the Ask AI client | Up to 200 rows fetched, 50 shown |

**Why both returns in `daily_moves`.** In the first smoke test, the lead asked for NVDA from Nov 27 to Dec 4. The tool reported −7.0%, which was measured from the Nov 25 close ($149.30) because it included Nov 27's own move. The lead paired that −7.0% with the Nov 27 close of $150.49, but from $150.49 the move is −7.8%. The tool now prints both returns, each with its closes:

```
Including Fri 2026-11-27's own move: from the previous close ($149.30) to the 2026-12-04 close ($138.81), -7.0%.
From the 2026-11-27 close ($150.49) to the 2026-12-04 close: -7.8%.
```

---

## 5. Guardrails and caps

| Guardrail | Where | What it stops |
|---|---|---|
| Research gate | `ask.py` | Claude being called for an everyday question |
| Run cap hook | `AgentRunCap` (PreToolUse on `Agent\|Task`) | More than 4 researchers, or more than 5 runs in all. The 5th run is kept for the fact-checker, so a many-stock question can't use it up. A run the CLI turns down before it starts (its 4-at-once limit) is handed back. A refused call tells the lead to draft with what it has |
| Depth 1, 4 concurrent | SDK env | Sub-subagents, and runaway parallelism |
| Turn limits | lead 20, researchers 12, checker 8 | Loops |
| Budget | `max_budget_usd` (default $1.50) | Overspend. The run stops, the last draft is kept with a warning, and status is `budget` |
| Tool allowlist | `tools=[...]`, `allowed_tools=[...]` | Shell and file access |
| Read-only database | `atlas_reader`, `READ ONLY`, 15 s timeout | Writes, and long scans |
| SQL validator | sqlglot AST walk | Non-SELECT statements and dangerous functions in generated SQL |
| Marketaux cap | 4 requests per question | Burning the free plan's quota |
| Fact-checker | 1 run, re-opens sources, checks figures | Wrong numbers, misdated or misread sources |
| Answer rules | lead prompt | Advice, price targets, and index averages written up as index returns |
| No fallback to Claude | `check_local_model` | Silent spend when Ollama is down |
| Replay never goes live | `cassettes.load` | A missing recording returns an error instead of spending money |

---

## 6. Memory, caching and logging

- **Conversation memory** (`memory.py`): the last 3 turns (question, top symbols, summary) plus the last ticker. They go into the router, SQL writer and narrator prompts, so "their names" or "what about volume?" resolve.
- **Research follow-ups** resume the same Agent SDK session (`ask_research_session`), so the team remembers what it found. **Clear history** drops the turns and the session.
- **Decision caches** (`cache.py`, 12 h, 200 entries each) hold the router's decision, generated SQL and narration, never database results.
  - Keys fold in `PROMPT_VERSION`, model, last ticker, transcript hash and the normalised question.
  - Research keys are prefixed (`research::`, `|research`), so they never mix with the public app's entries.
- **Audit log** (`nl_queries`): one row per question. Research rows have:
  - `path='research'`;
  - status `success`, `budget_exceeded`, `max_turns` or `error`;
  - `template_params` = `{cost_usd, agents, lead_model, fact_checked, searches, pages}`;
  - `raw_response` = the JSON trail: agents and reports, searches, pages, tool calls, session id and answer.
- **Cassettes** (section 8): a whole run on disk, for free replay.

---

## 7. What the user sees

While a research question runs, the thinking card shows a live clock and one line per event:

```
Research team · lead claude-sonnet-5-5
  company-researcher started: NVDA news Dec 1–4
  [company-researcher] searched "nvidia stock december 4 2026"
  [company-researcher] read reuters.com
  macro-researcher started: chip stocks Dec 4
  fact-checker started
  fact-checker done
```

The finished answer shows:

- the markdown answer, with sources;
- a caption: `Research team · lead … · 4 agents · fact-checked · 6 searches · 9 pages read · $0.27 · 1m 32s` (plus `replay of the <date> run` for a cassette);
- **Numbers and headlines the team used:** price charts and daily-move tables from `daily_moves`, the `market_context` facts, and headline cards;
- **Research trail:** each agent's brief, status and report, the searches, the pages read, and the tool calls;
- a warning if the run hit the budget or a turn limit, or wasn't fact-checked.

---

## 8. Recording and replaying runs (cassettes)

A live run costs money and never comes out the same twice. A **cassette** is a JSON file holding one run exactly as it happened:

- every SDK message the stream produced, as tagged JSON (`_type` + fields), with its arrival time;
- the `ToolRecord`s the market tools returned;
- the cap counters and a result summary.

They live in `tests/cassettes/research/`, one file per question, named from the normalised question:

```
why-did-nvda-fall-last-week.3f2a9c1e.json
```

**Replay** feeds those messages back through the same `run_research` loop. That brings back the progress events, the answer, the trail, the charts and the cost exactly as recorded, without calling Claude, the database or Marketaux.

**What replay doesn't do:** run the agents again. After changing a prompt, an agent, a tool or the data, re-record to see the new behaviour.

A question with no cassette fails with a message that says how to record it. Replay never falls back to a live run.

```bash
# record a run (billed)
.venv/bin/python -m src.research.suite --record --question "Why did AAPL rise on Oct 31?"

# replay it (free)
.venv/bin/python -m src.research.suite --replay --question "Why did AAPL rise on Oct 31?" --events --speed 4
```

**In the dashboard**, turn on **Use recorded runs** (next to **Deep research** on the Ask AI tab).

- The recorded questions appear as buttons.
- Clicking one replays the team's run at 4× speed: live progress, the answer, "Numbers and headlines the team used", and the research trail.
- A typed research question replays its recording if there is one, and says so if there isn't.
- Replays skip the question limits and the `nl_queries` log, and are never resumed as a live session.
- Without an API key, the toggle stays on.

Two settings in your local `configuration.json` go with it:

- `"research_record": true` saves every live research run;
- `"research_replay": true` answers research questions from the recordings at 4× speed, with no Claude calls. Replay mode doesn't need an API key.

---

## 9. The FAANG + NVDA test suite

`src/research/suite.py` defines six scenarios, each about a real move in the data as of the Dec 4, 2026 close.

| Scenario | Question | What it exercises | Expected team |
|---|---|---|---|
| `nvda-week` | Why did NVDA fall last week? | One stock over a week | 3–4 |
| `googl-day` | Why did GOOGL drop on October 29? | Single-day, stock-specific move (−12.6%, 13.7 pts worse than the average stock) | 3 |
| `nvda-surge` | Why did NVDA surge on November 23? | Big move on a broad up day (+31.5% vs +3.2%) | 3–4 |
| `nflx-vs-googl` | Why did NFLX fall while GOOGL rose last week? | Two-stock comparison | 4–5 |
| `faang-month` | Why did NVDA and NFLX drop over the past month while META held up? | Three stocks over a month | 5–6 |
| `faang-cap` | Why did META, AAPL, AMZN, NFLX and GOOGL move the way they did last week? | More stocks than researchers: the cap, and the fact-checker's kept run | 6 (cap reached) |

Every run is checked for:

- **finished;**
- **cap held:** 5 runs or fewer;
- **fact-checked;**
- **answer format:** 4 sections;
- **confidence labels;**
- **sources linked;**
- **no advice;**
- **team size** in the expected range;
- **cap reached** (cap scenario);
- **"specific" in the scope line** (`googl-day`).

```bash
.venv/bin/python -m src.research.suite --list                        # recorded or missing
.venv/bin/python -m src.research.suite --record                      # record what's missing (billed)
.venv/bin/python -m src.research.suite --record --force --only nvda-week
.venv/bin/python -m src.research.suite --replay                      # free; writes REPORT.md
.venv/bin/python -m src.research.suite --replay --only faang-cap --events --speed 4
```

`--replay` writes `tests/cassettes/research/REPORT.md`. For each scenario it lists the checks, the team, the cost and the full answer.

### The recorded answers, checked against the database

On Dec 5, 2026, six checkers each compared one recorded answer, figure by figure, with the database. That came to 121 figures: moves, closes, point gaps to the sector, sector and index averages, volume ratios and day/date pairs. **None was wrong.** They did find four wording and framing problems, which led to these prompt changes:

| Found | Example | Prompt change |
|---|---|---|
| Sector averages written as sector returns | "Information Technology fell 6.8%" | Sector figures follow the same rule as index figures: "the average Information Technology stock …". The fact-checker now flags it |
| A source's figure next to the database's | A wire story's "fell 7.5%" (intraday) beside the −7.8% close-to-close move | State the close-to-close move from the tools, without repeating the source's number |
| Rebound not mentioned | NVDA +31.5% on Nov 23 came the trading day after a tech-wide drop (the average IT stock −6.8%) | For a big one-day move, check the trading day before it |
| "Moved with the market" for a move twice the market's size | META −5.9% vs −2.4% for the average stock, the worst in its sector | Size counts: say how much more the stock moved |

The six cassettes were recorded before these prompt changes. They replay what the team did then. Re-record them (`--record --force`, about $1.90) to see the changes in action.

The unit tests (`tests/test_research_cassettes.py`) need no network. They:

- record a scripted run;
- replay it with the SDK and the database patched to fail if touched;
- check that the answer, trail, events and cap counts all match.

---

## 10. Configuration

These keys go in a local `src/config/configuration.json` and stay out of GitHub Actions. The server sets `research_agents` and the spending and visitor limits for Deep research (see below); `local_model`, `research_record` and `research_replay` stay local.

| Key | Default | Meaning |
|---|---|---|
| `local_model` | `""` | Ollama model for the everyday steps, e.g. `qwen3.8:27b`. Empty = `anthropic_model` (Haiku), as deployed |
| `local_model_url` | `http://localhost:11434` | Ollama server |
| `research_agents` | `false` | Turns research mode on |
| `research_model` | `claude-sonnet-5-5` | The lead. `claude-opus-5-5` also works; the specialists stay on Sonnet 5.5 |
| `research_budget_usd` | `1.5` | Hard cap per question |
| `research_record` | `false` | Save each live research run as a cassette |
| `research_replay` | `false` | Answer research questions from cassettes; no Claude calls |

Setup: pull the model once with `ollama pull qwen3.8:27b`, then start the dashboard with `./start.sh` and pick a mode: `recorded` (the default) or `live` turn research on, `local` uses only the local model, `standard` is as deployed. The mode overrides `research_agents`, `research_replay` and `local_model` for that run (`MARKET_ATLAS_MODE`, applied in `settings.apply_launch_mode`), so the keys above only need setting for what the modes leave alone, such as `research_model` and `research_budget_usd`. With `local_model` set it checks Ollama is installed and the model downloaded; Ollama itself starts on the first everyday question and stops when the dashboard does; with `research_agents` on it installs `requirements-research.txt`. To check the router on the local model (free):

```bash
.venv/bin/python -m src.ai.eval_router --research
```

`claude-agent-sdk` is in `requirements.txt` so the hosted app can run the team, but `src.research` is imported only when research mode is on. To turn it on in the hosted app, set `RESEARCH_AGENTS='true'` (and optionally the limits) in the server's settings file, which also needs `ANTHROPIC_API_KEY` and `DB_URL_READONLY`. `CLIENT_IP_HEADER` makes the limits count each visitor by IP address ([self-hosting.md](self-hosting.md)).

---

## 11. Cost and time

Measured on live runs on Dec 5, 2026, all-Sonnet:

| Question | Agents | Searches / pages | Cost | Time |
|---|---|---|---|---|
| Why did NVDA fall last week? | 4 | 6 / 9 | $0.27 | ~1.5 min |
| Why did Biogen jump on December 3? | 3 | 1 / 2 | $0.10 | under 1 min |
| Why did financial stocks fall last week? | 5 | 6 / 2 | $0.23 | 1 min 41 s |
| Why did ADI and HPE both drop on November 24? | 5 | 6 / 7 | $0.25 | 1 min 16 s |

The FAANG + NVDA suite, recorded the same evening (every check passes; details in [REPORT.md](../tests/cassettes/research/REPORT.md)):

| Scenario | Agents | Searches / pages | Cost | Time |
|---|---|---|---|---|
| `nvda-week` | 4 | 5 / 10 | $0.25 | 71 s |
| `googl-day` | 3 | 1 / 4 | $0.11 | 48 s |
| `nvda-surge` | 4 | 7 / 6 | $0.23 | 74 s |
| `nflx-vs-googl` | 5 | 10 / 3 | $0.32 | 76 s |
| `faang-month` | 6 | 13 / 14 | $0.50 | 120 s |
| `faang-cap` | 6 | 14 / 6 | $0.47 | 90 s |

That's $1.88 for all six. Replaying them costs nothing.

The first `faang-cap` recording found a design flaw. The lead sent 5 researchers at once, and the CLI ran 4 and turned one down. The cap still counted that run, so the fact-checker was refused and the answer went out unchecked. The cap now keeps the last run for the fact-checker and hands back runs that never started. In the re-recording, the lead briefed researchers on two stocks each and the answer was fact-checked.

Where the money goes:

- most input tokens are cached re-reads of each agent's own conversation;
- web search is billed per search;
- the specialists run at effort `medium`.

An Opus 5.5 lead costs roughly twice as much per token as a Sonnet lead.

---

## 12. Failure modes

| What happens | What the user sees | Status in `nl_queries` |
|---|---|---|
| Ollama not running | started on the first everyday question, stopped on exit; if it can't start, the tab says why and nothing is sent to Claude | none |
| Model not pulled | "pull the model" on the tab; nothing is sent to Claude | none |
| SDK not installed | Setup note: install `requirements-research.txt` | none |
| Budget reached | The answer so far, with a warning; marked not fact-checked if the checker didn't finish | `budget_exceeded` |
| Turn limit reached | Same, with a turn-limit warning | `max_turns` |
| 5th researcher, or a 6th run, requested | Refused in the trail ("denied"); the lead drafts with what it has and still gets its fact-checker run | `success` |
| The CLI turns a researcher down (more than 4 at once) | "not started" in the trail; the run is handed back to the cap | `success` |
| Fact-checker failed or was cut off | `_Not fact-checked._` on the answer | `success` |
| SDK or CLI error | Error message; `run_research` never raises | `error` |
| No cassette in replay mode | "No recording for …" with the record command | `error` |
| Marketaux quota hit (4 per question) | The tool says so; researchers rely on web search | — |

---

## 13. File map

| File | Role |
|---|---|
| `src/dashboard/ask.py` | Ask AI tab: research gate, everyday chain, limits, history |
| `src/dashboard/ask_research.py` | `looks_like_why`, live progress, logging, the research answer view |
| `src/dashboard/app.py` | `_ask_ai_setup`: local client, research config, record/replay |
| `src/ai/client.py` | `AIClient`; local (Ollama) mode, `check_local_model` |
| `src/ai/intent_router.py` | Router, research hint, bare-JSON fallback for local models |
| `src/ai/narrate.py` | One-line answer and follow-ups; "why" follow-ups in research mode |
| `src/ai/recap.py` | Daily recap; `FACTS_AS_OF_SQL` for `market_context` |
| `src/ai/eval_router.py` | Router accuracy and latency per model |
| `src/research/agents.py` | Lead prompt, specialist definitions, `MAX_AGENT_RUNS` |
| `src/research/tools.py` | The `market` MCP server and its formatters |
| `src/research/orchestrator.py` | Options, cap hook, message loop, record/replay |
| `src/research/cassettes.py` | Cassette format, save/load, message (de)serialisation |
| `src/research/suite.py` | FAANG + NVDA scenarios, checks, record/replay CLI, report |
| `src/research/smoke.py` | One live question with its trail and cost |
| `src/marketdata/trading_days.py` | `close_time` (4pm New York), `biggest_move`, `utc_day_bounds` |
| `tests/test_research_*.py`, `tests/test_ai_client_local.py` | No-network tests for all of the above |
| `tests/cassettes/research/` | Recorded runs and `REPORT.md` |
| `docs/architecture/` | System design diagram (HTML source, PNG, renderer) |

---

## Related

- [System design diagram (HTML source)](architecture/research-mode-architecture.html)
- [Suite report: recorded FAANG + NVDA runs](../tests/cassettes/research/REPORT.md)
- [User guide](user-guide.md)
- [Developer guide](development.md)
- [Deployment runbook](deployment.md)
- [Self-hosting on your own server](self-hosting.md)
- [Database setup, including the read-only role](database-setup.md)
- [Agent context for the whole codebase](../AGENTS.md)
- [Readme](../readme.md)

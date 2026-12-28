---
type: Guide
title: Deployment runbook
description: Set up and run the hosted Market Atlas, from the Neon database and the GitHub Actions data jobs to the dashboard server at marketatlas.fyi, plus day-2 operations.
resource: ../.github/workflows
tags: [market-atlas, deployment, neon, github-actions, operations]
timestamp: 2026-12-28T08:05:00Z
status: current
audience: developers
---

# Deployment runbook

Hosting setup:

- **Neon** (Postgres) holds the data.
- **GitHub Actions** runs the data updates.
- **A small Linux server** behind Caddy serves the dashboard at
  marketatlas.fyi ([self-hosting.md](self-hosting.md)).

Neon's free plan covers the database; the paid pieces are the Marketstack
Basic plan and Anthropic API usage.

Follow the phases in order for a fresh deployment.

---

## Phase 1 — Neon database

1. Sign up at <https://neon.com> and create a project on the **Free** plan
   (1 GB storage per project, 100 compute-hours a month). The full 10-year
   dataset is about 365 MB.

2. Copy the **direct** connection string (host *without* `-pooler`). The
   pooled endpoint rejects the `statement_timeout` startup option the Ask AI
   tab sets, so the app must use the direct one. It looks like:
   ```
   postgresql://neondb_owner:PASSWORD@ep-xxxx.REGION.aws.neon.tech/neondb?sslmode=require&channel_binding=require
   ```

3. Open the Neon **SQL Editor** (or `psql`) and run the table and
   `atlas_reader` SQL from [database-setup.md](database-setup.md).

4. Build the read-only connection string by swapping in `atlas_reader` and
   its password. Keep both strings handy.

The compute scales to zero after 5 idle minutes, so the first page load
after a quiet spell takes a moment longer.

---

## Phase 2 — Load data

Either start fresh or copy an existing database.

**Fresh:** point `src/config/configuration.json` at the new `db_url`, then:
```bash
python -m src.sync_constituents      # index membership from Wikipedia
python -m src.load_sectors           # GICS sectors from data/gics_sectors.json
python -m src.backfill.backfill_10y  # historical bars (one-time, ~1 request/symbol)
```

**Copy from another Postgres** (tables already created in Phase 1):
```bash
pg_dump --data-only --no-owner --no-privileges \
  --table='public.*' "$OLD_DB_URL" | psql "$NEW_DB_URL"
```

Verify with the row-count query in [database-setup.md](database-setup.md).

---

## Phase 3 — GitHub Actions

In the GitHub repo (`abankar1/MarketAtlas`) → **Settings → Secrets and
variables → Actions**, add:

| Secret name         | Value                                                     |
| ------------------- | --------------------------------------------------------- |
| `DB_URL`            | Read-write (direct) Neon connection string                |
| `MARKETDATA_TOKEN`  | Marketstack API key                                       |
| `ANTHROPIC_API_KEY` | Anthropic API key (sector classifier for new symbols)     |
| `MARKETAUX_TOKEN`   | Marketaux API key (optional; kept so one set covers both) |

`DB_URL_READONLY` is not needed here — only the dashboard uses it.

`.github/workflows/daily-update.yml` runs from `main` on Tuesday, Thursday and
Saturday at 09:17 UTC (1:17am PST / 2:17am PDT), fetching every day since the last run. Marketstack bills
one request per symbol, even when 100 symbols share one call, so a run costs
about 550 requests (~7,150 a month). That needs the **Basic** plan (10,000 a
month); a daily schedule (~12,000) would go over it. Manual runs cost the same,
so use them sparingly.

To test it: **Actions → Daily market data update → Run workflow**.

---

## Phase 4 — Dashboard server

Follow the one-time setup in [self-hosting.md](self-hosting.md#one-time-setup).
It installs the app under `/opt/marketatlas`, runs it with systemd behind
Caddy, and deploys the `release` branch.

The server's settings go in `/etc/marketatlas/marketatlas.env`, copied from
[deploy/marketatlas.env.example](../deploy/marketatlas.env.example). It takes
the same keys as `configuration.json`, upper-cased, with each value in single
quotes. At minimum:

```sh
DB_URL='postgresql://neondb_owner:...@ep-xxxx.REGION.aws.neon.tech/neondb?sslmode=require'
DB_URL_READONLY='postgresql://atlas_reader:...@ep-xxxx.REGION.aws.neon.tech/neondb?sslmode=require'
MARKETDATA_TOKEN='...'
ANTHROPIC_API_KEY='sk-ant-...'
MARKETAUX_TOKEN='...'
CLIENT_IP_HEADER='X-Real-IP'
```

Use the direct Neon hosts, as in Phase 1. `RESEARCH_AGENTS='true'` turns
on Deep research; its limits are in [self-hosting.md](self-hosting.md#limits).

Then smoke test <https://marketatlas.fyi>:
- Heatmap loads with the Top 5 movers and the "Prices as of …" line.
- Stock Detail draws a chart; News shows headlines.
- Ask AI answers "top gainer last week".
- With Deep research on, its switch shows at the top of the Ask AI tab.

### The old address

marketatlas.streamlit.app, where the dashboard ran on Streamlit Community
Cloud, now only redirects to marketatlas.fyi. The redirect is a separate
one-file Streamlit app, kept outside this repo. It shows a "moved" line
with a link and sends the browser on to `marketatlas.fyi/?ref=streamlit.app`,
so the usage log can tell those visits apart; it has no settings and never
touches the database or any API. Keep it deployed: once an app is deleted,
its streamlit.app address is free for anyone to claim.

---

## Phase 5 — Day-2 operations

- **Releasing** — work lands on `main` through PRs; the server deploys from
  `release`, so merge `main` → `release` to ship. The server checks
  `release` every 5 minutes, deploys a new commit, and goes back to the
  previous one if the new version fails its health check
  ([self-hosting.md](self-hosting.md#deploys)).
- **Rotating secrets** — reset passwords in the Neon console (Roles), then
  update the GitHub Actions secrets and `/etc/marketatlas/marketatlas.env`
  on the server, and restart the app (`sudo systemctl restart marketatlas`).
- **Watching the daily job** — GitHub → Actions → "Daily market data update".
  Each run logs its Marketstack calls, the requests billed for them (one per
  symbol, ~550 a run) and how many symbols are current. A run fails only if
  the batched update fails.
- **Watching the server** — the app's status and log, and what the deploy
  timer did; the commands are in
  [self-hosting.md](self-hosting.md#everyday-commands).
- **Who visits** — each visit's `session_load` row in `usage_events` has the
  visitor's IP and the `?ref=` tag of the link they came in on
  (`streamlit.app` for the old address; none for a typed address, a
  bookmark, a search result or an untagged link). Tag your own links the
  same way, e.g. `marketatlas.fyi/?ref=linkedin`. Visits by source this week:

  ```sql
  SELECT coalesce(source, 'no tag') AS source,
         count(*) AS visits, count(DISTINCT ip) AS addresses
  FROM usage_events
  WHERE event_type = 'session_load' AND ts > now() - interval '7 days'
    AND user_agent NOT ILIKE '%headless%'
  GROUP BY 1 ORDER BY 2 DESC;
  ```

  The row only appears once a browser runs the page, so most bots never get
  one. Bots that run pages in headless Chrome do, such as the link-preview
  bot that follows the redirect after each change to it; the `user_agent`
  line leaves them out. Every request, bots included, is in Caddy's access
  log on the server.
- **Cost watch** — Neon usage page (storage and compute-hours), the
  Marketstack dashboard (requests), and Anthropic usage.

---

## Troubleshooting

**"Missing database configuration"**
The app found no `db_url`. On the server, check that
`/etc/marketatlas/marketatlas.env` sets `DB_URL` (value in single quotes,
comments on their own lines), then restart the app. Locally, check
`src/config/configuration.json`, or `.streamlit/secrets.toml` if you use
one: straight quotes, no duplicate keys, and keys at the top level or all
under `[market_atlas]`.

**"unsupported startup parameter in options: statement_timeout"**
`db_url_readonly` points at the pooled (`-pooler`) host. Use the direct one.

**Dashboard boots but every query says "no data"**
`db_url` points at an empty database. Re-run Phase 2.

**Ask AI returns "permission denied for table …"**
`atlas_reader` is missing SELECT. Re-run the GRANT statements from
[database-setup.md](database-setup.md); the `ALTER DEFAULT PRIVILEGES` line
covers tables created later.

**A new index member has no prices**
Marketstack sometimes lists a renamed or newly listed ticker a few days late
(it returns 422). The daily job retries it every run and picks it up once
Marketstack has it.

**The site doesn't load, or shows a certificate or connection error**
See the table in [self-hosting.md](self-hosting.md#troubleshooting).

---

## Related

- [self-hosting.md](self-hosting.md): the dashboard server: setup, limits and deploys
- [database-setup.md](database-setup.md): table and read-only role SQL
- [development.md](development.md): configuration keys and running locally
- [research-mode.md](research-mode.md): how Deep research works and what it costs
- [AGENTS.md](../AGENTS.md): module, schema and constraint reference

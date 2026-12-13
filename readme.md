---
type: Guide
title: Market Atlas
description: What Market Atlas does, what you can do with it, and how to start it on your own computer.
tags: [market-atlas, stocks, dashboard, getting-started]
timestamp: 2026-12-13T04:30:00Z
audience: users
---

# Market Atlas

See how the stocks in the S&P 500, NASDAQ-100 and Dow 30 are moving, and
ask questions about them in plain English.

---

## What you can do

- **Heatmap**: every stock as a tile, sized by how much of it traded and
  coloured by how it did. A short recap of the latest trading day sits on
  top, with the day's biggest gainers and losers.
- **Ask AI**: type a question such as *"Top 10 NASDAQ-100 movers this
  week"* or *"How is NVDA doing?"* and get a short answer, a chart and the
  data behind it. Follow-ups like *"what about volume?"* work too.
- **Sector Synopsis**: how each sector did, and its best and worst stocks.
- **Stock Detail**: a price chart for any stock, with indicators such as
  moving averages, RSI and MACD. Compare up to 5 stocks on one chart.
- **News**: recent headlines for a stock, each marked positive, neutral or
  negative.

Every tab except Ask AI can be filtered by index and time range: 24 hours,
1 week, 1 month, 3 months, 6 months, 1 year, or dates you pick.

A full tour of every tab is in the [user guide](docs/user-guide.md).

---

## Start it on your computer

### What you need

- A Mac or Linux computer with Python 3.12 or newer.
- A Postgres database with the price data. [Database setup](docs/database-setup.md)
  creates the tables, and the [developer guide](docs/development.md#data-workflow-order-matters)
  shows how to load the prices.
- A few keys, all with free tiers:
  - [Marketstack](https://marketstack.com) for prices;
  - [Anthropic](https://console.anthropic.com) for Ask AI;
  - optionally, [Marketaux](https://www.marketaux.com) for the News tab.

### Set up once

Copy the settings file:

```bash
cp src/config/configuration.json.example src/config/configuration.json
```

Then open `src/config/configuration.json` and fill in your database
address and keys. This file stays on your computer; it's never uploaded.

### Start

```bash
./start.sh
```

It asks which mode to start in. Press **Enter** for the first one:

1. **Recorded research runs** (default): questions about *why* a stock
   moved replay answers the research team gave earlier. Free.
2. **Live research team**: *why* questions go to the research team live.
   Each question costs a little (there's a spending cap per question).
3. **Local model only**: everyday questions are answered by a model on
   your computer. No research team.
4. **Standard**: everyday questions only; no research team.

Modes 2 and 3 are explained below. Your choice applies to this run only;
your settings file isn't changed.

When everything is ready, the dashboard opens in your browser at
<http://localhost:8501>. Press **Ctrl+C** in the terminal to stop it.

The first start takes a few minutes while it installs what it needs. After
that it's ready in a few seconds.

Other options:
- `./start.sh --mode standard` skips the question;
- `./start.sh --port 8502` uses another port;
- `./start.sh --help` lists everything.

---

## About the research team and the local model

The start modes above switch on two extras for Ask AI:

- **A model on your own computer.** Everyday questions are answered by a
  free model running on your machine through [Ollama](https://ollama.com),
  so they cost nothing. Install Ollama and download the model once
  (`ollama pull qwen3.8:27b`). Ollama starts by itself when the first
  question needs it, and stops when the dashboard does.
- **A research team for "why" questions.** Questions like *"Why did NVDA
  fall last week?"* go to a small team of AI agents. They look up the price
  moves, search the news and check each other's facts. The answer gives each
  reason with a confidence level and its sources.

The hosted app has the research team too: turn on **Deep research** at the
top of the Ask AI tab and ask a question. Live research is limited to a few
questions a day for each visitor, and for the whole site.

In recorded mode the Ask AI tab lists the recorded questions as buttons.
Click one to watch the team's answer play back. The **Use recorded runs**
switch on the tab moves between recorded and live answers at any time.

How it all works: [research mode](docs/research-mode.md).

---

## Good to know

- Prices are end-of-day closing prices, not live quotes.
- Ask AI only reads the data; it can't change anything. Each person can ask
  20 questions an hour.
- Nothing here is financial advice.

---

## For developers

- [Developer guide](docs/development.md): configuration, the data jobs,
  how Ask AI works, command line tools and the project layout.
- [Deployment](docs/deployment.md): how the hosted app is set up: Neon,
  GitHub Actions and the dashboard server.
- [Self-hosting](docs/self-hosting.md): running the dashboard on your own
  server behind Caddy, with resource and per-visitor limits.
- [AGENTS.md](AGENTS.md): full reference of every module, table and rule.

---

## License

© 2026. All rights reserved. The code is public to read; no license is
granted to copy, modify or host it.

---

## Related

- [User guide](docs/user-guide.md)
- [Developer guide](docs/development.md)
- [Research mode](docs/research-mode.md)
- [Database setup](docs/database-setup.md)
- [Deployment](docs/deployment.md)
- [AGENTS.md](AGENTS.md)

"""
The research test suite: FAANG + NVDA questions, recorded once, replayed for free.

Each scenario exercises one path through the research team (one stock over
a week, a single-day stock-specific move, a two-stock comparison, a case that
must hit the 5-run cap...). The questions are about real moves in the data
as of the Dec 4, 2026 close.

    # what is recorded, what is missing
    .venv/bin/python -m src.research.suite --list

    # record the missing scenarios (live: billed, about $0.10-0.40 each)
    .venv/bin/python -m src.research.suite --record
    .venv/bin/python -m src.research.suite --record --force --only nvda-week

    # replay every recording: no Claude, database or Marketaux calls
    .venv/bin/python -m src.research.suite --replay
    .venv/bin/python -m src.research.suite --replay --only faang-cap --speed 4 --events

    # any other question
    .venv/bin/python -m src.research.suite --record --question "Why did AAPL rise on Oct 31?"

Replay checks each recording against its scenario's expectations and writes
tests/cassettes/research/REPORT.md. To watch a recording in the dashboard
instead, set "research_replay": true in configuration.json and ask the same
question on the Ask AI tab.
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import cassettes
from .agents import MAX_AGENT_RUNS


@dataclass(frozen=True)
class Scenario:
    name: str
    question: str
    path: str                 # what it exercises
    agents: tuple[int, int]   # expected team size, lead included (min, max)
    facts: str                # the move in the data, for the reader
    scope: str = ""           # word expected in the market-wide line, if any
    cap: bool = False         # should run into the 5-run cap


SUITE: list[Scenario] = [
    Scenario(
        "nvda-week", "Why did NVDA fall last week?",
        "one stock over a week", (3, 4),
        "NVDA -7.8% Mon Nov 30 to Fri Dec 4; -7.8% on Fri alone, 4.9 pts worse than tech",
    ),
    Scenario(
        "googl-day", "Why did GOOGL drop on October 29?",
        "single-day, stock-specific move", (3, 3),
        "GOOGL -12.6% on Thu Oct 29, 13.7 pts worse than the average stock",
        scope="specific",
    ),
    Scenario(
        "nvda-surge", "Why did NVDA surge on November 23?",
        "single day, big move on a broad up day", (3, 4),
        "NVDA +31.5% on Mon Nov 23 while the average stock rose 3.2%",
    ),
    Scenario(
        "nflx-vs-googl", "Why did NFLX fall while GOOGL rose last week?",
        "two-stock comparison", (4, 5),
        "Last week NFLX -4.8%, GOOGL +3.8% (GOOGL +7.3% on Mon Nov 30)",
    ),
    Scenario(
        "faang-month", "Why did NVDA and NFLX drop over the past month while META held up?",
        "three-stock comparison over a month", (5, 6),
        "Nov 4 to Dec 4: NVDA -30.6%, NFLX -12.7%, META -0.7%",
    ),
    Scenario(
        "faang-cap", "Why did META, AAPL, AMZN, NFLX and GOOGL move the way they did last week?",
        "five stocks: more researchers than the cap allows", (6, 6),
        "Last week META -0.5%, AAPL -3.5%, AMZN +0.2%, NFLX -4.8%, GOOGL +3.8%",
        cap=True,
    ),
]
BY_NAME = {s.name: s for s in SUITE}

_SECTIONS = ("**What happened**", "**Why**", "**Market-wide or stock-specific**", "**Sources**")
_CONFIDENCE = re.compile(r"\b(strong|moderate|weak)\b", re.I)
_LINK = re.compile(r"https?://")
_ADVICE = re.compile(r"\b(buy|sell|hold) (rating|the stock|now)\b|\bprice target of\b|\bwe (expect|predict)\b", re.I)


def check(s: Scenario | None, r) -> list[tuple[str, bool, str]]:
    """(check, passed, detail) for one finished run."""
    a = r.answer or ""
    team = 1 + r.agent_runs
    out = [
        ("finished", r.status == "success", r.status + (f": {r.error[:80]}" if r.error else "")),
        ("cap held", r.agent_runs <= MAX_AGENT_RUNS, f"{r.agent_runs} of {MAX_AGENT_RUNS} runs, {r.agent_denied} refused"),
        ("fact-checked", r.fact_checked, "checker finished" if r.fact_checked else "no finished checker run"),
        ("answer format", all(x in a for x in _SECTIONS),
         "missing " + ", ".join(x.strip("*") for x in _SECTIONS if x not in a) if not all(x in a for x in _SECTIONS) else "4 sections"),
        ("confidence labels", bool(_CONFIDENCE.search(a)), ", ".join(sorted({m.lower() for m in _CONFIDENCE.findall(a)})) or "none"),
        ("sources linked", bool(_LINK.search(a)), f"{len(_LINK.findall(a))} links"),
        ("no advice", not _ADVICE.search(a), "clean" if not _ADVICE.search(a) else _ADVICE.search(a).group(0)),
    ]
    if s is not None:
        lo, hi = s.agents
        out.append(("team size", lo <= team <= hi, f"{team} agents, expected {lo}-{hi}" if lo != hi else f"{team} agents, expected {lo}"))
        if s.cap:
            out.append(("cap reached", r.agent_runs == MAX_AGENT_RUNS, f"{r.agent_runs} of {MAX_AGENT_RUNS} runs used"))
        if s.scope:
            line = next((ln for ln in a.splitlines() if "Market-wide or stock-specific" in ln), "")
            out.append((f"scope says '{s.scope}'", s.scope in line.lower(), line[:90] or "no scope line"))
    return out


def _config(args, replay: bool):
    from src.ai.client import AIClient
    from src.config.settings import load_settings
    from .orchestrator import ResearchConfig

    st = load_settings()
    cdir = args.dir or str(cassettes.DEFAULT_DIR)
    if replay:
        return ResearchConfig(api_key="", db_url_readonly="", replay_dir=cdir,
                              replay_speed=args.speed)
    local = args.local_model or st.local_model
    query_client = (AIClient(model=local, base_url=st.local_model_url) if local
                    else AIClient(api_key=st.anthropic_api_key, model=st.anthropic_model))
    return ResearchConfig(
        api_key=st.anthropic_api_key, db_url_readonly=st.db_url_readonly,
        model=args.model or st.research_model, budget_usd=st.research_budget_usd,
        marketaux_token=st.marketaux_token, query_client=query_client, record_dir=cdir,
    )


def _targets(args) -> list[tuple[Scenario | None, str]]:
    if args.question:
        return [(None, q) for q in args.question]
    names = args.only or [s.name for s in SUITE]
    unknown = [n for n in names if n not in BY_NAME]
    if unknown:
        sys.exit(f"Unknown scenario(s): {', '.join(unknown)}. Known: {', '.join(BY_NAME)}")
    return [(BY_NAME[n], BY_NAME[n].question) for n in names]


def _print_result(label: str, r, checks, events: bool, log: list) -> None:
    print(f"\n=== {label} ===")
    if events:
        for e in log:
            who = "" if e.agent == "lead" else f"[{e.agent}] "
            print(f"   {who}{e.text}")
    print(f"   {1 + r.agent_runs} agents · {'fact-checked' if r.fact_checked else 'NOT fact-checked'} · "
          f"{len(r.searches)} searches · {len(r.pages)} pages · ${r.cost_usd:.2f} · {r.duration_ms / 1000:.0f}s"
          + (f" · replay of {r.replayed_from}" if r.replayed_from else ""))
    for name, ok, detail in checks:
        print(f"   {'PASS' if ok else 'FAIL'}  {name:<22} {detail}")
    print("\n" + (r.answer or f"(no answer) {r.error or ''}"))


def _report(rows: list[tuple[Scenario | None, str, object, list]], path: Path) -> None:
    import datetime as dt
    stamp = max((str(r.replayed_from) for _, _, r, _ in rows if r.replayed_from), default="")
    lines = [
        # Open Knowledge Format frontmatter; timestamp = the newest recording,
        # so replaying unchanged cassettes leaves the file unchanged.
        "---", "type: Report", "title: Research suite report",
        'description: "Recorded FAANG + NVDA research runs replayed through the orchestrator: '
        'checks, team, cost and answer for each scenario."',
        "resource: ../../../src/research/suite.py",
        "tags: [research-mode, test-suite, cassettes]",
        f'timestamp: "{stamp or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}"',
        "---", "",
        "# Research suite report", "",
        "Generated by `python -m src.research.suite --replay`. Each run is a recorded",
        "cassette replayed through the orchestrator; no API calls.", "",
        "| Scenario | Path | Agents | Fact-checked | Searches | Pages | Cost | Time | Checks |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    total = 0.0
    for s, q, r, checks in rows:
        total += r.cost_usd
        passed = sum(ok for _, ok, _ in checks)
        lines.append(
            f"| {s.name if s else q} | {s.path if s else 'ad hoc'} | {1 + r.agent_runs} | "
            f"{'yes' if r.fact_checked else 'no'} | {len(r.searches)} | {len(r.pages)} | "
            f"${r.cost_usd:.2f} | {r.duration_ms / 1000:.0f}s | {passed}/{len(checks)} |"
        )
    lines += ["", f"Total recorded cost: ${total:.2f}.", ""]
    for s, q, r, checks in rows:
        lines += [f"## {s.name if s else q}", "", f"**Question:** {q}  "]
        if s:
            lines += [f"**In the data:** {s.facts}  "]
        lines += [f"**Recorded:** {r.replayed_from} · lead {r.model}", ""]
        for name, ok, detail in checks:
            lines.append(f"- {'PASS' if ok else '**FAIL**'} {name}: {detail}")
        lines += ["", "**Team:**", ""]
        for ag in r.agents:
            lines.append(f"- {ag['type']} ({ag['status']}): {ag.get('description', '')}")
        lines += ["", "**Answer:**", "", r.answer or f"(none: {r.error})", ""]
    lines += ["---", "", "## Related", "",
              "- [Ask AI research mode: how data flows through the system](../../../docs/research-mode.md)",
              "- [System design diagram](../../../docs/architecture/research-mode-architecture.html)", ""]
    path.write_text("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="Record and replay the research test suite")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="show scenarios and recordings")
    mode.add_argument("--record", action="store_true", help="run live and save cassettes (billed)")
    mode.add_argument("--replay", action="store_true", help="replay cassettes (free)")
    ap.add_argument("--only", nargs="+", metavar="NAME", help="scenario names")
    ap.add_argument("--question", nargs="+", help="ad hoc question(s) instead of the suite")
    ap.add_argument("--force", action="store_true", help="re-record scenarios already recorded")
    ap.add_argument("--speed", type=float, default=0.0, help="replay pacing (1 = as recorded, 0 = instant)")
    ap.add_argument("--events", action="store_true", help="print the progress lines too")
    ap.add_argument("--model", help="lead model for --record (default research_model)")
    ap.add_argument("--local-model", help="Ollama model for query_market_data (default local_model)")
    ap.add_argument("--dir", help=f"cassette folder (default {cassettes.DEFAULT_DIR})")
    args = ap.parse_args()
    cdir = Path(args.dir or cassettes.DEFAULT_DIR)

    if args.list:
        for s in SUITE:
            p = cassettes.cassette_path(s.question, cdir)
            print(f"  {'recorded' if p.exists() else 'MISSING '}  {s.name:<14} {s.question}")
        extra = {x["question"] for x in cassettes.shelf(cdir)} - {s.question for s in SUITE}
        for q in sorted(q for q in extra if q):
            print(f"  recorded  {'(ad hoc)':<14} {q}")
        return 0

    from .orchestrator import run_research_sync

    targets = _targets(args)
    if args.record and not args.force:
        targets = [(s, q) for s, q in targets if not cassettes.cassette_path(q, cdir).exists()]
        if not targets:
            print("Everything is recorded. Use --force to re-record.")
            return 0
    cfg = _config(args, replay=args.replay)
    if args.record:
        print(f"Recording {len(targets)} question(s) live with {cfg.model}; each is billed "
              f"(capped at ${cfg.budget_usd:.2f}).")

    rows, failed = [], 0
    for s, q in targets:
        log: list = []
        r = run_research_sync(q, cfg, on_event=log.append)
        checks = check(s, r)
        failed += sum(not ok for _, ok, _ in checks)
        rows.append((s, q, r, checks))
        _print_result(s.name if s else q, r, checks, args.events, log)

    if args.replay and rows:
        report = cdir / "REPORT.md"
        _report(rows, report)
        print(f"\nReport: {report}")
    spent = sum(r.cost_usd for _, _, r, _ in rows)
    print(f"\n{len(rows)} run(s), {failed} failed check(s), "
          + (f"${spent:.2f} recorded cost." if args.replay else f"${spent:.2f} spent."))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

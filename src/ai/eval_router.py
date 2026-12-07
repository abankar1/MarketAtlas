"""
Router check: how well a model picks the right template, and how fast.

Sends three sets of questions through intent_router.route and prints
accuracy, format failures (no valid <json>), parameter failures (a template
picked with params its spec rejects) and latency:

  examples   every template's nl_examples (the router's prompt shows these,
             so this is the easy set)
  held-out   paraphrases the prompt doesn't contain, plus questions that
             should fall through to generated SQL (expected: none)
  research   with --research: "why" questions that should go to the
             research team, and the held-out set again under the research
             hint (it must not pull data questions into research)

    .venv/bin/python -m src.ai.eval_router            # local_model from the config (free)
    .venv/bin/python -m src.ai.eval_router --claude   # anthropic_model (billed, a few cents)
    .venv/bin/python -m src.ai.eval_router --research
"""
from __future__ import annotations

import argparse
import statistics
import time
from dataclasses import dataclass

from src.ai.client import AIClient, AIClientError
from src.ai.intent_router import RoutedTemplate, RoutingMiss, RoutingResearch, route
from src.ai.nl_to_sql import GenerationError
from src.ai.query_templates import TEMPLATES, TemplateError, render

NONE, RESEARCH = "(none)", "(research)"

# (question, expected template | NONE)
HELD_OUT: list[tuple[str, str]] = [
    ("Biggest gainers in the S&P 500 over the last two weeks", "top_movers_by_period"),
    ("Which Dow stocks lost the most this month?", "top_movers_by_period"),
    ("Tech stocks in the NASDAQ-100 up at least 15% over the past 60 days", "sector_movers_with_min_return"),
    ("How did MSFT and GOOGL do over the last 6 months?", "symbols_performance"),
    ("Is Tesla up or down this year?", "symbols_performance"),
    ("Plot Apple's closing price over the past year", "symbol_price_history"),
    ("How close is AMD to its 52-week high?", "symbols_52w_range"),
    ("NASDAQ-100 names making fresh 52-week highs in the last 7 days", "new_52w_highs_lows"),
    ("Which sectors did worst in the Dow over the past quarter?", "sector_performance"),
    ("Typical daily trading volume for META over the last 60 days", "symbol_avg_volume"),
    ("Which stocks had unusually heavy volume today, at least 4x normal?", "volume_spike_detector"),
    ("How many Health Care companies are in the S&P 500?", "sector_count_by_index"),
    ("What was NVDA's lowest close in March 2025?", NONE),
    ("Which stock had the largest single-day gain in the past year?", NONE),
    ("Average daily return of the Utilities sector on Fridays this year", NONE),
]

WHY: list[str] = [
    "Why did NVDA drop on Friday?",
    "What drove the selloff in tech stocks last week?",
    "What caused Oracle's fall this week?",
    "Why are energy stocks up this month?",
    "What was behind Apple's jump on November 4?",
    "Any news that explains why AMD slid yesterday?",
    "Explain the rally in Health Care stocks this week",
    "What's driving the move in CRWV?",
]

CHIPS = [
    "How are the Magnificent 7 stocks performing over the past month?",
    "What are the biggest Information Technology decliners over the last 30 days?",
    "Which sectors are holding up best over the past month?",
    "How far is NVDA trading below its 52-week high?",
    "How have the new NASDAQ-100 additions CRWV, NBIS and ALAB done over the past 3 months?",
    "Which S&P 500 stocks hit a new 52-week low in the past week?",
]
CHIP_EXPECTED = [
    "symbols_performance", "top_movers_by_period", "sector_performance",
    "symbols_52w_range", "symbols_performance", "new_52w_highs_lows",
]


@dataclass
class Case:
    group: str
    question: str
    expected: str
    research: bool = False


@dataclass
class Outcome:
    case: Case
    got: str
    ok: bool
    format_error: bool
    param_error: bool
    seconds: float
    detail: str = ""


def cases(with_research: bool) -> list[Case]:
    out = [
        Case("examples", q, t.name) for t in TEMPLATES.values() for q in t.nl_examples
    ]
    out += [Case("examples", q, e) for q, e in zip(CHIPS, CHIP_EXPECTED)]
    out += [Case("held-out", q, e) for q, e in HELD_OUT]
    if with_research:
        out += [Case("why (research hint)", q, RESEARCH, research=True) for q in WHY]
        out += [Case("held-out (research hint)", q, e, research=True) for q, e in HELD_OUT]
    return out


def run_case(client: AIClient, case: Case) -> Outcome:
    t0 = time.monotonic()
    try:
        r = route(client, case.question, research=case.research)
    except GenerationError as e:
        return Outcome(case, "format error", False, True, False, time.monotonic() - t0, str(e)[:160])
    except AIClientError as e:
        return Outcome(case, "client error", False, False, False, time.monotonic() - t0, str(e)[:160])
    secs = time.monotonic() - t0
    if isinstance(r, RoutingResearch):
        got = RESEARCH
    elif isinstance(r, RoutingMiss):
        got = NONE
    else:
        got = r.name
    param_error, detail = False, ""
    if isinstance(r, RoutedTemplate):
        try:
            render(r.name, r.params)
        except TemplateError as e:
            param_error, detail = True, str(e)[:160]
        detail = detail or str(r.params)
    ok = got == case.expected and not param_error
    return Outcome(case, got, ok, False, param_error, secs, detail)


def report(results: list[Outcome], label: str) -> None:
    print(f"\nModel: {label}")
    groups: dict[str, list[Outcome]] = {}
    for r in results:
        groups.setdefault(r.case.group, []).append(r)
    for g, rs in groups.items():
        n = len(rs)
        ok = sum(r.ok for r in rs)
        fmt = sum(r.format_error for r in rs)
        par = sum(r.param_error for r in rs)
        secs = sorted(r.seconds for r in rs)
        p90 = secs[min(n - 1, int(round(0.9 * (n - 1))))]
        print(
            f"  {g:<26} {ok}/{n} correct ({ok / n:.0%}) · format errors {fmt} · "
            f"param errors {par} · median {statistics.median(secs):.1f}s · p90 {p90:.1f}s"
        )
    misses = [r for r in results if not r.ok]
    if misses:
        print("\n  Misses:")
        for r in misses:
            print(f"   [{r.case.group}] {r.case.question}")
            print(f"      expected {r.case.expected}, got {r.got}"
                  + (f" · {r.detail}" if r.detail else ""))


def main() -> int:
    from src.config.settings import load_settings

    parser = argparse.ArgumentParser(description="Check the intent router on a model")
    parser.add_argument("--claude", action="store_true",
                        help="use anthropic_model instead of local_model (billed)")
    parser.add_argument("--research", action="store_true",
                        help="also check the research-mode hint")
    parser.add_argument("--limit", type=int, help="run only the first N questions")
    parser.add_argument("--local-model", help="Ollama model (default: local_model from the config)")
    parser.add_argument("--local-url", help="Ollama server (default: local_model_url)")
    args = parser.parse_args()

    s = load_settings()
    if args.claude:
        client = AIClient(api_key=s.anthropic_api_key, model=s.anthropic_model)
    else:
        model = args.local_model or s.local_model
        if not model:
            print("Set local_model in the config or pass --local-model (or --claude).")
            return 2
        client = AIClient(model=model, base_url=args.local_url or s.local_model_url)

    todo = cases(args.research)[: args.limit]
    print(f"Routing {len(todo)} questions on {client.label}…")
    results = []
    for i, c in enumerate(todo, 1):
        r = run_case(client, c)
        results.append(r)
        mark = "ok " if r.ok else "MISS"
        print(f"  {i:>3} {mark} {r.seconds:5.1f}s  {c.question[:70]}", flush=True)
    report(results, client.label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

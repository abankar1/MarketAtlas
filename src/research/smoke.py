"""
Run one research question from the command line and print the trail.

    .venv/bin/python -m src.research.smoke "Why did NVDA fall last week?"
    .venv/bin/python -m src.research.smoke "..." --model claude-opus-5-5 --budget 2

Uses the keys in the local config. Each run is billed to the Anthropic API
key (about $0.30-1.10 per question with the default Sonnet team).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter

from src.config.settings import load_settings

from .orchestrator import ResearchConfig, ResearchEvent, run_research_sync


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one research question")
    parser.add_argument("question")
    parser.add_argument("--model", help="lead model (default: research_model from the config)")
    parser.add_argument("--budget", type=float, help="spend cap in USD (default: research_budget_usd)")
    parser.add_argument("--no-query-tool", action="store_true",
                        help="leave out query_market_data (no local model calls)")
    parser.add_argument("--json", metavar="PATH", help="also write the trail as JSON")
    args = parser.parse_args()

    s = load_settings()
    if not s.anthropic_api_key or not s.db_url_readonly:
        print("anthropic_api_key and db_url_readonly must be set in the config.", file=sys.stderr)
        return 2

    query_client = None
    if s.local_model and not args.no_query_tool:
        from src.ai.client import AIClient
        query_client = AIClient(model=s.local_model, base_url=s.local_model_url)

    cfg = ResearchConfig(
        api_key=s.anthropic_api_key,
        db_url_readonly=s.db_url_readonly,
        model=args.model or s.research_model,
        budget_usd=args.budget or s.research_budget_usd,
        marketaux_token=s.marketaux_token,
        query_client=query_client,
    )
    t0 = time.monotonic()

    def show(ev: ResearchEvent) -> None:
        print(f"[{time.monotonic() - t0:6.1f}s] {ev.agent:>18} · {ev.text}", flush=True)

    print(f"Question: {args.question}\nLead: {cfg.model} · budget ${cfg.budget_usd:.2f}\n")
    r = run_research_sync(args.question, cfg, on_event=show)

    print("\n" + "=" * 72)
    print(r.answer or "(no answer)")
    print("=" * 72)
    types = Counter(a["type"] for a in r.agents if a["status"] != "denied")
    print(f"Status: {r.status}" + (f" ({r.error})" if r.error else ""))
    print(
        f"Agents: {1 + r.agent_runs} (lead + {r.agent_runs}: "
        + (", ".join(f"{n}×{t}" for t, n in types.items()) or "none") + ")"
        + (f"; {r.agent_denied} refused by the cap" if r.agent_denied else "")
    )
    print(f"Fact-checked: {'yes' if r.fact_checked else 'no'}")
    print(f"Searches: {len(r.searches)} · pages read: {len(r.pages)} · data tool calls: {len(r.records)}")
    print(f"Cost: ${r.cost_usd:.3f} · time: {r.duration_ms / 1000:.0f}s · lead turns: {r.num_turns}")
    for q in r.searches:
        print(f"  search ({q['agent']}): {q['query']}")
    for p in r.pages:
        print(f"  page ({p['agent']}): {p['url']}")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(r.trail(), f, indent=2, default=str)
        print(f"Trail written to {args.json}")
    return 0 if r.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())

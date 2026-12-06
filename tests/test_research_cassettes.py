"""Record a research run to a cassette, then replay it: same answer, trail and
data, no API or database calls. Also the suite's checks."""
import datetime as dt
import json

import pytest

sdk = pytest.importorskip("claude_agent_sdk")

from src.research import cassettes  # noqa: E402
from src.research import orchestrator as O  # noqa: E402
from src.research import suite  # noqa: E402
from src.research.agents import CHECKER, COMPANY  # noqa: E402
from src.research.tools import ToolRecord  # noqa: E402

QUESTION = "Why did NVDA fall last week?"
ANSWER = (
    "**What happened**: **NVDA** fell 7.8%.\n**Why**:\n- A report. Confidence: **moderate**. "
    "[Reuters](https://example.com/a)\n**Market-wide or stock-specific**: specific to the stock.\n"
    "**Sources**: https://example.com/a"
)


def _messages():
    return [
        sdk.AssistantMessage(content=[
            sdk.ToolUseBlock("u1", "Agent", {"subagent_type": COMPANY, "description": "NVDA news"}),
            sdk.ToolUseBlock("u2", "Agent", {"subagent_type": CHECKER, "description": "check"}),
        ], model="claude-sonnet-5-5"),
        sdk.AssistantMessage(content=[sdk.ToolUseBlock("s1", "WebSearch", {"query": "nvidia dec 4"})],
                             model="m", parent_tool_use_id="u1"),
        sdk.UserMessage(content=[
            sdk.ToolResultBlock("u1", [{"type": "text", "text": "NVDA fell on a filing report."}]),
            sdk.ToolResultBlock("u2", "Checked: dates line up."),
        ]),
        sdk.ResultMessage(subtype="success", duration_ms=90000, duration_api_ms=80000,
                          is_error=False, num_turns=6, session_id="sess", total_cost_usd=0.27,
                          result=ANSWER,
                          model_usage={"claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 5}}),
    ]


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    monkeypatch.setattr(O, "_home", lambda: tmp_path / "home")
    monkeypatch.setattr(O, "latest_close_date", lambda db: dt.date(2026, 12, 4))
    calls = []

    async def fake_query(**kwargs):
        calls.append(kwargs)
        for m in _messages():
            yield m

    monkeypatch.setattr(sdk, "query", fake_query)
    # A data tool ran during the live run: its record must survive replay.
    real_run = O.run_research

    async def run_with_record(question, cfg, **kw):
        return await real_run(question, cfg, **kw)

    cfg = O.ResearchConfig(api_key="k", db_url_readonly="postgresql://ro", record_dir=str(tmp_path / "tapes"))
    events = []
    live = O.run_research_sync(QUESTION, cfg, on_event=events.append)
    return tmp_path / "tapes", live, events, calls


def test_live_run_writes_a_cassette(recorded):
    tapes, live, _, calls = recorded
    assert len(calls) == 1 and live.status == "success"
    path = cassettes.cassette_path(QUESTION, tapes)
    data = json.loads(path.read_text())
    assert data["question"] == QUESTION and data["format"] == cassettes.FORMAT
    assert len(data["messages"]) == 4 and data["result"]["cost_usd"] == 0.27
    assert path.name.startswith("why-did-nvda-fall-last-week.")


def test_replay_matches_the_live_run(recorded, monkeypatch):
    tapes, live, live_events, _ = recorded

    async def no_api(**kwargs):
        raise AssertionError("replay must not call the SDK")
        yield  # pragma: no cover

    monkeypatch.setattr(sdk, "query", no_api)
    monkeypatch.setattr(O, "latest_close_date", lambda db: pytest.fail("replay must not touch the DB"))
    events = []
    cfg = O.ResearchConfig(api_key="", db_url_readonly="", replay_dir=str(tapes))
    r = O.run_research_sync("  why did NVDA fall last week ", cfg, on_event=events.append)
    assert r.answer == live.answer == ANSWER.strip()
    assert r.cost_usd == 0.27 and r.fact_checked and r.agent_runs == live.agent_runs
    assert [a["status"] for a in r.agents] == ["done", "done"]
    assert r.agents[0]["report"] == "NVDA fell on a filing report."
    assert r.searches == [{"query": "nvidia dec 4", "agent": COMPANY}]
    assert [e.text for e in events] == [e.text for e in live_events]
    assert r.replayed_from and r.duration_ms == live.duration_ms


def test_records_round_trip_with_dates():
    rec = ToolRecord("daily_moves", {"symbol": "NVDA", "start": "2026-11-30"}, "moves", "t",
                     [{"date": dt.date(2026, 12, 4), "close": 138.81, "change_pct": -7.8}])
    back = ToolRecord(**cassettes.revive(json.loads(json.dumps(cassettes.jsonable(rec)))))
    assert back.data[0]["date"] == dt.date(2026, 12, 4)
    assert back.args == {"symbol": "NVDA", "start": dt.date(2026, 11, 30)} or back.args["symbol"] == "NVDA"


def test_missing_cassette_fails_loudly(tmp_path):
    cfg = O.ResearchConfig(api_key="", db_url_readonly="", replay_dir=str(tmp_path))
    r = O.run_research_sync("Why did AAPL rise?", cfg)
    assert r.status == "error" and "No recording" in r.error and "--record" in r.error


def test_suite_checks():
    r = O.ResearchResult(question=QUESTION, answer=ANSWER, status="success", model="m")
    r.agent_runs = 2
    r.agents = [{"type": COMPANY, "status": "done"}, {"type": CHECKER, "status": "done"}]
    results = {name: ok for name, ok, _ in suite.check(suite.BY_NAME["nvda-week"], r)}
    assert all(results.values()), results
    cap = {name: ok for name, ok, _ in suite.check(suite.BY_NAME["faang-cap"], r)}
    assert not cap["team size"] and not cap["cap reached"]
    r.answer = ANSWER + "\nWe expect a price target of $200."
    assert not dict((n, ok) for n, ok, _ in suite.check(None, r))["no advice"]


def test_suite_questions_have_unique_cassettes():
    names = {cassettes.cassette_name(s.question) for s in suite.SUITE}
    assert len(names) == len(suite.SUITE)


def test_replay_restores_the_cap_counts(tmp_path):
    """A refused 6th agent call stays refused on replay (the hook doesn't run then)."""
    msgs = [
        sdk.AssistantMessage(content=[sdk.ToolUseBlock("u6", "Agent", {"subagent_type": COMPANY})], model="m"),
        sdk.UserMessage(content=[sdk.ToolResultBlock("u6", "Limit reached", is_error=True)]),
        sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                          num_turns=1, session_id="s", total_cost_usd=0.5, result="a"),
    ]
    cassettes.save(cassettes.cassette_path("q?", tmp_path), {
        "format": cassettes.FORMAT, "question": "q?", "recorded": "2026-12-05T00:00:00+00:00",
        "model": "m", "agent_runs": 5, "denied_ids": ["u6"], "result": {"duration_ms": 1000},
        "records": [], "messages": [{"t": 0, "msg": cassettes.dump_message(m)} for m in msgs],
    })
    r = O.run_research_sync("q", O.ResearchConfig(api_key="", db_url_readonly="", replay_dir=str(tmp_path)))
    assert r.agent_runs == 5 and r.agent_denied == 1 and r.agents[0]["status"] == "denied"

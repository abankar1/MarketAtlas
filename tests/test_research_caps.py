"""Tests for src/research — the agent-run cap, run isolation and result helpers."""
import asyncio
import datetime as dt
import json

import pytest

pytest.importorskip("claude_agent_sdk")

from src.research import orchestrator as O  # noqa: E402
from src.research.agents import CHECKER, COMPANY, MACRO, MAX_AGENT_RUNS, lead_prompt  # noqa: E402
from src.research.tools import ResearchContext, ToolRecord  # noqa: E402


@pytest.fixture
def options(monkeypatch, tmp_path):
    monkeypatch.setattr(O, "_home", lambda: tmp_path)
    cfg = O.ResearchConfig(api_key="sk-test", db_url_readonly="postgresql://ro", budget_usd=1.25)
    ctx = ResearchContext(db_url_readonly="postgresql://ro", marketaux_token="tok",
                          today=dt.date(2026, 12, 5))
    cap = O.AgentRunCap()
    opts = O.build_options(cfg, ctx, cap, latest=dt.date(2026, 12, 4), resume="sess-1")
    return opts, cap, tmp_path


def _pre_tool(name, tool_use_id):
    return {"hook_event_name": "PreToolUse", "tool_name": name,
            "tool_input": {"subagent_type": COMPANY, "prompt": "p"},
            "tool_use_id": tool_use_id, "session_id": "s"}


def _allowed_in_foreground(out):
    spec = out["hookSpecificOutput"]
    return (spec["permissionDecision"] == "allow"
            and spec["updatedInput"] == {"subagent_type": COMPANY, "prompt": "p",
                                         "run_in_background": False})


def test_cap_allows_five_then_denies():
    cap = O.AgentRunCap()
    for i in range(MAX_AGENT_RUNS):
        assert _allowed_in_foreground(cap.decide(_pre_tool("Agent", f"t{i}"), f"t{i}"))
    denied = cap.decide(_pre_tool("Agent", "t5"), "t5")
    out = denied["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert "Answer with what you have" in out["permissionDecisionReason"]
    assert cap.allowed == MAX_AGENT_RUNS and cap.denied_ids == {"t5"}
    # Other tools are never counted or blocked.
    assert cap.decide(_pre_tool("WebSearch", "w"), "w") == {}
    assert cap.decide(_pre_tool("Task", "t6"), "t6")["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_hook_is_wired_into_options(options):
    opts, cap, _ = options
    (matcher,) = opts.hooks["PreToolUse"]
    assert matcher.matcher == "Agent|Task"
    hook = matcher.hooks[0]

    async def six_calls():
        return [await hook(_pre_tool("Agent", f"a{i}"), f"a{i}", None) for i in range(6)]

    results = asyncio.run(six_calls())
    assert all(_allowed_in_foreground(r) for r in results[:5])
    assert results[5]["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_run_is_isolated_and_capped(options):
    opts, _, home = options
    assert opts.tools == ["Agent", "WebSearch", "WebFetch"]        # no Bash/Read/Write/Edit
    assert opts.setting_sources == [] and opts.skills == []
    assert opts.strict_mcp_config and opts.verbatim_prompts
    assert opts.permission_mode == "dontAsk"
    assert set(opts.mcp_servers) == {"market"}
    assert "mcp__market__daily_moves" in opts.allowed_tools
    assert "mcp__market__company_headlines" in opts.allowed_tools
    assert "mcp__market__query_market_data" not in opts.allowed_tools   # no query client
    assert opts.max_turns == O.LEAD_MAX_TURNS and opts.max_budget_usd == 1.25
    assert opts.resume == "sess-1" and opts.model == O.DEFAULT_MODEL
    env = opts.env
    assert env["ANTHROPIC_API_KEY"] == "sk-test"
    assert env["CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"] == "1"
    assert env["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] == "4"
    assert env["CLAUDE_CONFIG_DIR"] == str(home / "claude")
    assert opts.cwd == str(home / "work")


def test_specialists(options):
    opts, _, _ = options
    agents = opts.agents
    assert set(agents) == {COMPANY, MACRO, CHECKER}
    for a in agents.values():
        assert a.model == "claude-sonnet-5-5" and a.effort == "medium"
        assert a.background is False
        assert "Agent" not in a.tools                     # no sub-subagents
    assert agents[COMPANY].maxTurns == 12 and agents[MACRO].maxTurns == 12
    assert agents[CHECKER].maxTurns == 8
    assert "mcp__market__company_headlines" in agents[COMPANY].tools
    assert "WebSearch" not in agents[CHECKER].tools
    assert set(agents[CHECKER].tools) == {
        "WebFetch", "mcp__market__daily_moves", "mcp__market__market_context",
    }


def test_lead_prompt_has_dates_and_limits():
    p = lead_prompt(dt.date(2026, 12, 5), dt.date(2026, 12, 4))
    assert "Today is Sat 2026-12-05" in p and "latest close in the data is Fri 2026-12-04" in p
    assert f"At most {MAX_AGENT_RUNS} researcher runs" in p
    assert "Not fact-checked" in p


def test_result_helpers():
    r = O.ResearchResult(question="q", answer="a", status="success", model="m")
    r.agents = [
        {"type": COMPANY, "status": "done", "description": "d", "report": "x"},
        {"type": CHECKER, "status": "cut off", "description": "d", "report": ""},
    ]
    assert not r.fact_checked
    r.agents[1]["status"] = "done"
    assert r.fact_checked
    r.records = [
        ToolRecord("daily_moves", {"symbol": "NVDA"}, "moves", "t"),
        ToolRecord("market_context", {"date": "2026-12-04", "symbol": None}, "context", "t"),
        ToolRecord("company_headlines", {"symbol": "AMD"}, "error", "limit"),
        ToolRecord("market_context", {"date": "2026-12-04", "symbol": "NVDA"}, "context", "t"),
    ]
    assert r.symbols == ["NVDA"]
    r.model_usage = {
        "claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 100,
                              "cacheCreationInputTokens": 20, "webSearchRequests": 3},
        "claude-haiku-4-5": {"inputTokens": 1, "outputTokens": 1},
    }
    assert r.tokens() == {"input": 11, "output": 6, "cache_read": 100,
                          "cache_creation": 20, "web_searches": 3}
    json.dumps(r.trail(), default=str)


def test_errors_never_raise(monkeypatch, tmp_path):
    """A run whose CLI can't start comes back as status='error', not an exception."""
    monkeypatch.setattr(O, "_home", lambda: tmp_path)
    monkeypatch.setattr(O, "latest_close_date", lambda db: dt.date(2026, 12, 4))

    def broken_query(**kwargs):
        raise RuntimeError("CLI not found")

    import claude_agent_sdk
    monkeypatch.setattr(claude_agent_sdk, "query", broken_query)
    cfg = O.ResearchConfig(api_key="k", db_url_readonly="postgresql://ro")
    r = O.run_research_sync("Why did NVDA fall?", cfg)
    assert r.status == "error" and "CLI not found" in r.error and r.answer == ""


def test_background_agents_are_tracked_to_the_end(monkeypatch, tmp_path):
    """If a subagent still runs in the background, its "launched" stub must not
    mark it done; the task messages finish it. Several results: cost is the
    largest cumulative total, turns add up."""
    import claude_agent_sdk as sdk

    monkeypatch.setattr(O, "_home", lambda: tmp_path)
    monkeypatch.setattr(O, "latest_close_date", lambda db: dt.date(2026, 12, 4))

    def result(cost, turns, text=None):
        return sdk.ResultMessage(subtype="success", duration_ms=5000, duration_api_ms=4000,
                                 is_error=False, num_turns=turns, session_id="sess",
                                 total_cost_usd=cost, result=text)

    stub = "Async agent launched successfully. agentId: a1 (internal ID)"
    messages = [
        sdk.AssistantMessage(content=[
            sdk.ToolUseBlock("u1", "Agent", {"subagent_type": COMPANY, "description": "NVDA news"}),
            sdk.ToolUseBlock("u2", "Agent", {"subagent_type": CHECKER, "description": "check"}),
        ], model="m"),
        sdk.UserMessage(content=[sdk.ToolResultBlock("u1", stub), sdk.ToolResultBlock("u2", stub)]),
        sdk.TaskStartedMessage(subtype="task_started", data={}, task_id="t1", description="d",
                               uuid="x", session_id="sess", tool_use_id="u1"),
        sdk.TaskStartedMessage(subtype="task_started", data={}, task_id="t2", description="d",
                               uuid="x", session_id="sess", tool_use_id="u2"),
        result(0.05, 1),
        sdk.TaskNotificationMessage(subtype="task_notification", data={}, task_id="t1",
                                    status="completed", output_file="f",
                                    summary="NVDA fell on a filing-delay report.",
                                    uuid="x", session_id="sess", tool_use_id="u1"),
        sdk.TaskUpdatedMessage(subtype="task_updated", data={}, task_id="t2",
                               patch={"status": "completed"}),
        result(0.31, 2, "**What happened**: NVDA fell."),
    ]
    events = []

    async def fake_query(**kwargs):
        for m in messages:
            yield m

    monkeypatch.setattr(sdk, "query", fake_query)
    cfg = O.ResearchConfig(api_key="k", db_url_readonly="postgresql://ro")
    r = O.run_research_sync("Why did NVDA fall?", cfg, on_event=events.append)
    assert r.status == "success" and r.answer == "**What happened**: NVDA fell."
    company, checker = r.agents
    assert company["status"] == "done" and company["report"] == "NVDA fell on a filing-delay report."
    assert checker["status"] == "done" and r.fact_checked
    # The launch stub itself never produced an "agent done" event.
    assert [e.text for e in events if e.kind == "agent_done"] == [
        f"{COMPANY} done", f"{CHECKER} done"]
    assert r.cost_usd == 0.31 and r.num_turns == 3 and len(r.segments) == 2


def test_unfinished_background_checker_is_not_fact_checked(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk

    monkeypatch.setattr(O, "_home", lambda: tmp_path)
    monkeypatch.setattr(O, "latest_close_date", lambda db: dt.date(2026, 12, 4))
    messages = [
        sdk.AssistantMessage(content=[
            sdk.ToolUseBlock("u2", "Agent", {"subagent_type": CHECKER, "description": "check"})],
            model="m"),
        sdk.UserMessage(content=[sdk.ToolResultBlock("u2", "Async agent launched successfully.")]),
        sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                          num_turns=1, session_id="s", total_cost_usd=0.1, result="answer"),
    ]

    async def fake_query(**kwargs):
        for m in messages:
            yield m

    monkeypatch.setattr(sdk, "query", fake_query)
    r = O.run_research_sync("q", O.ResearchConfig(api_key="k", db_url_readonly="postgresql://ro"))
    assert r.agents[0]["status"] == "cut off" and not r.fact_checked

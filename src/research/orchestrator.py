"""
Runs one research question through the Claude Agent SDK.

The lead agent works from the market tools (src/research/tools.py) and the
three specialists (src/research/agents.py). Limits come from the runtime,
not from the prompt alone:
  - at most MAX_AGENT_RUNS specialist runs per question, the last one kept
    for the fact-checker: a PreToolUse hook refuses a 5th researcher (and
    anything past the 5th run) and tells the lead to answer;
  - at most 4 specialists at once, and no sub-subagents (env caps);
  - turn limits per agent, and max_budget_usd for the whole run.

Each run is isolated from the user's own Claude setup: its own config dir,
no settings, CLAUDE.md, skills, memory or MCP servers from anywhere else,
and only the tools listed here. Bash, Read, Write and Edit don't exist for it.

The message stream is turned into progress events for the UI and a trail
(agents, searches, pages read, tool calls, cost) kept with the answer.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import datetime as dt
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import cassettes
from .agents import CHECKER, MAX_AGENT_RUNS, build_agents, lead_prompt
from .tools import ResearchContext, ToolRecord, build_server, latest_close_date, tool_names

AGENT_TOOLS = ("Agent", "Task")          # the subagent tool's current and older name
BUILTIN_TOOLS = ["Agent", "WebSearch", "WebFetch"]
LEAD_MAX_TURNS = 20
MAX_CONCURRENT_AGENTS = 4
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_BUDGET_USD = 1.5


def _home() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "market-atlas" / "research"


@dataclass
class ResearchConfig:
    api_key: str
    db_url_readonly: str
    model: str = DEFAULT_MODEL
    budget_usd: float = DEFAULT_BUDGET_USD
    marketaux_token: str = ""
    query_client: Any = None            # AIClient for query_market_data (local model)
    record_dir: str | None = None       # save each live run as a cassette here
    replay_dir: str | None = None       # replay cassettes from here; never call Claude
    replay_speed: float = 0.0           # replay pacing: 1 = as recorded, 4 = 4x, 0 = no pauses
    daily_limit: int = 10               # live research questions per server per day (replays are free)
    visitor_limit: int = 3              # live research questions per visitor per day
    max_concurrent: int = 2             # live research runs at once on this server


@dataclass
class ResearchEvent:
    kind: str          # tool | agent_start | agent_done | search | fetch | status
    text: str
    agent: str = "lead"


@dataclass
class ResearchResult:
    question: str
    answer: str
    status: str                        # success | budget | max_turns | error
    model: str
    error: str | None = None
    session_id: str | None = None
    cost_usd: float = 0.0
    duration_ms: int = 0
    num_turns: int = 0
    usage: dict = field(default_factory=dict)
    model_usage: dict = field(default_factory=dict)   # per model, lead + specialists
    agents: list[dict] = field(default_factory=list)
    searches: list[dict] = field(default_factory=list)
    pages: list[dict] = field(default_factory=list)
    records: list[ToolRecord] = field(default_factory=list)
    agent_runs: int = 0                # specialist runs the cap allowed
    agent_denied: int = 0              # Agent calls refused by the cap
    segments: list[dict] = field(default_factory=list)   # one per ResultMessage
    replayed_from: str | None = None   # cassette recording time when replayed

    @property
    def fact_checked(self) -> bool:
        return any(a["type"] == CHECKER and a["status"] == "done" for a in self.agents)

    def tokens(self) -> dict[str, int]:
        """Token totals across every model the run used."""
        keys = {
            "input": "inputTokens", "output": "outputTokens",
            "cache_read": "cacheReadInputTokens", "cache_creation": "cacheCreationInputTokens",
            "web_searches": "webSearchRequests",
        }
        return {
            k: sum(int((u or {}).get(v) or 0) for u in self.model_usage.values())
            for k, v in keys.items()
        }

    @property
    def symbols(self) -> list[str]:
        """Tickers the data tools looked at, in first-seen order."""
        out: list[str] = []
        for r in self.records:
            s = (r.args or {}).get("symbol")
            if s and s not in out and r.kind != "error":
                out.append(s)
        return out

    def trail(self) -> dict:
        """JSON-friendly record of the run for the question log."""
        return {
            "model": self.model,
            "status": self.status,
            "error": self.error,
            "session_id": self.session_id,
            "cost_usd": round(self.cost_usd, 4),
            "duration_ms": self.duration_ms,
            "num_turns": self.num_turns,
            "agent_runs": self.agent_runs,
            "agent_denied": self.agent_denied,
            "segments": self.segments,
            "fact_checked": self.fact_checked,
            "usage": self.usage,
            "model_usage": self.model_usage,
            "agents": [
                {k: a.get(k) for k in ("type", "description", "status", "report")}
                for a in self.agents
            ],
            "searches": self.searches,
            "pages": self.pages,
            "tool_calls": [
                {"tool": r.tool, "args": r.args, "kind": r.kind, "title": r.title}
                for r in self.records
            ],
            "answer": self.answer,
        }


class AgentRunCap:
    """PreToolUse hook body: allow `limit` specialist runs, refuse the rest.

    The last run is kept for the fact-checker: researchers get `limit - 1`,
    the checker one. Otherwise a five-stock question spends every run on
    researchers and the answer goes out unchecked. A run the CLI turns down
    before it starts (its own 4-at-once limit) is handed back with refund().
    """

    def __init__(self, limit: int = MAX_AGENT_RUNS):
        self.limit = limit
        self.runs: dict[str, str] = {}      # tool_use_id -> subagent type
        self.denied_ids: set[str] = set()
        self.frozen = False                 # replay: counts come from the cassette
        self._restored = 0

    @property
    def allowed(self) -> int:
        return self._restored + len(self.runs)

    @allowed.setter
    def allowed(self, value: int) -> None:     # replay restores the recorded count
        self.runs.clear()
        self._restored = int(value)

    def refund(self, tool_use_id: str) -> None:
        if not self.frozen:
            self.runs.pop(tool_use_id, None)

    def _deny(self, tool_use_id: str | None, reason: str) -> dict:
        if tool_use_id:
            self.denied_ids.add(tool_use_id)
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}

    def decide(self, hook_input: dict, tool_use_id: str | None) -> dict:
        if hook_input.get("tool_name") not in AGENT_TOOLS:
            return {}
        kind = (hook_input.get("tool_input") or {}).get("subagent_type") or "agent"
        checker_runs = sum(1 for k in self.runs.values() if k == CHECKER)
        if self.allowed >= self.limit:
            return self._deny(tool_use_id, (
                f"Limit reached: {self.limit} runs per question. "
                "Answer with what you have, and say what you couldn't check."
            ))
        if kind != CHECKER and self.allowed - checker_runs >= self.limit - 1:
            return self._deny(tool_use_id, (
                f"Limit reached: {self.limit - 1} researcher runs per question; the last run "
                f"is kept for the {CHECKER}. Draft with what you have and send it to the {CHECKER}."
            ))
        self.runs[tool_use_id or f"run-{len(self.runs)}"] = kind
        # The CLI runs subagents in the background unless told otherwise; the
        # lead would then get a "launched" stub instead of the report. Several
        # foreground calls in one message still run in parallel.
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {**(hook_input.get("tool_input") or {}), "run_in_background": False},
            }
        }


def build_options(
    cfg: ResearchConfig,
    ctx: ResearchContext,
    cap: AgentRunCap,
    *,
    latest: dt.date | None,
    resume: str | None = None,
    stderr: Callable[[str], None] | None = None,
):
    """ClaudeAgentOptions for one question (kept separate so tests can inspect it)."""
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

    async def cap_hook(hook_input, tool_use_id, context):
        return cap.decide(hook_input, tool_use_id)

    market = tool_names(ctx)
    home = _home()
    config_dir, work_dir = home / "claude", home / "work"
    config_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    return ClaudeAgentOptions(
        model=cfg.model,
        system_prompt=lead_prompt(ctx.today, latest),
        agents=build_agents(market),
        mcp_servers={"market": build_server(ctx)},
        strict_mcp_config=True,
        tools=list(BUILTIN_TOOLS),
        allowed_tools=[*BUILTIN_TOOLS, *market],
        permission_mode="dontAsk",
        hooks={"PreToolUse": [HookMatcher(matcher="|".join(AGENT_TOOLS), hooks=[cap_hook])]},
        max_turns=LEAD_MAX_TURNS,
        max_budget_usd=cfg.budget_usd,
        setting_sources=[],
        skills=[],
        verbatim_prompts=True,
        cwd=str(work_dir),
        resume=resume,
        stderr=stderr,
        env={
            "ANTHROPIC_API_KEY": cfg.api_key,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1",
            "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": str(MAX_CONCURRENT_AGENTS),
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "DISABLE_AUTOUPDATER": "1",
        },
    )


def _domain(url: str) -> str:
    host = urlparse(url).netloc or url
    return host.removeprefix("www.")


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"
        )
    return ""


_ASYNC_LAUNCH = "Async agent launched"
_TASK_STATUS = {"completed": "done", "failed": "error", "stopped": "cut off", "killed": "cut off"}


def _field(msg: Any, name: str) -> Any:
    return getattr(msg, name, None) or (getattr(msg, "data", None) or {}).get(name)


def _task_finished(msg: Any, task_tool: dict[str, str]) -> tuple[str, str, str] | None:
    """(Agent tool_use id, status, report) when a background task ends, else None.

    The CLI reports the end as task_notification or as task_updated with a
    terminal status. task_updated has only the task id, so `task_tool` maps
    task ids to Agent tool_use ids (filled from task_started).
    """
    sub = _field(msg, "subtype")
    if sub == "task_notification":
        status, report = _field(msg, "status"), _field(msg, "summary") or ""
    elif sub == "task_updated":
        status, report = _field(msg, "status") or (_field(msg, "patch") or {}).get("status"), ""
    else:
        return None
    tool_use_id = _field(msg, "tool_use_id") or task_tool.get(_field(msg, "task_id") or "")
    if not tool_use_id or status not in _TASK_STATUS:
        return None
    return tool_use_id, _TASK_STATUS[status], str(report)


_TOOL_LABELS = {
    "daily_moves": lambda a: f"daily moves for {a.get('symbol', '?')} {a.get('start', '')} to {a.get('end', '')}",
    "market_context": lambda a: f"market on {a.get('date', '?')}" + (f" for {a['symbol']}" if a.get("symbol") else ""),
    "company_headlines": lambda a: f"headlines for {a.get('symbol', '?')} on {a.get('date', '?')}",
    "query_market_data": lambda a: f"data question: {a.get('question', '')}",
}


async def run_research(
    question: str,
    cfg: ResearchConfig,
    *,
    on_event: Callable[[ResearchEvent], None] | None = None,
    resume: str | None = None,
) -> ResearchResult:
    """One research run. Never raises for model or tool failures: see .status."""
    from claude_agent_sdk import (
        AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolResultBlock,
        ToolUseBlock, UserMessage, query,
    )

    started = time.monotonic()
    result = ResearchResult(question=question, answer="", status="error", model=cfg.model)

    def emit(kind: str, text: str, agent: str = "lead") -> None:
        if on_event is not None:
            try:
                on_event(ResearchEvent(kind, text, agent))
            except Exception:
                pass  # progress display must never break the run

    ctx = ResearchContext(
        db_url_readonly=cfg.db_url_readonly,
        marketaux_token=cfg.marketaux_token,
        query_client=cfg.query_client,
    )
    result.records = ctx.records
    cap = AgentRunCap()
    stderr_tail: list[str] = []

    def keep_stderr(line: str) -> None:
        stderr_tail.append(line)
        del stderr_tail[:-40]

    recording: list[dict] | None = None
    recorded_ms: int | None = None
    if cfg.replay_dir:
        # Replay: the recorded messages go through the same loop below; the
        # agents, the market tools and the cap hook don't run.
        try:
            tape = cassettes.load(question, cfg.replay_dir)
        except cassettes.CassetteMissing as e:
            result.error = str(e)
            return result
        ctx.records.extend(
            ToolRecord(**cassettes.revive(r)) for r in tape.get("records", [])
        )
        cap.allowed = int(tape.get("agent_runs") or 0)
        cap.frozen = True
        cap.denied_ids = set(tape.get("denied_ids") or [])
        result.model = tape.get("model") or result.model
        result.replayed_from = tape.get("recorded")
        recorded_ms = (tape.get("result") or {}).get("duration_ms")
        stream = _replay(tape["messages"], cfg.replay_speed)
    else:
        try:
            latest = await asyncio.to_thread(latest_close_date, cfg.db_url_readonly)
        except Exception:
            latest = None
        options = build_options(cfg, ctx, cap, latest=latest, resume=resume, stderr=keep_stderr)
        stream = _live(query, question, options)   # starts inside the try below
        if cfg.record_dir:
            recording = []
            stream = _record(stream, recording, started)

    by_id: dict[str, dict] = {}          # Agent tool_use id -> agent entry
    task_tool: dict[str, str] = {}       # background task id -> Agent tool_use id
    ran: set[str] = set()                # Agent calls the CLI actually started
    lead_texts: list[str] = []
    final: Any = None
    emit("status", "Getting the numbers")
    try:
        async for msg in stream:
            if isinstance(msg, AssistantMessage):
                parent = msg.parent_tool_use_id
                who = by_id[parent]["type"] if parent in by_id else ("lead" if parent is None else "agent")
                for b in msg.content:
                    if isinstance(b, ToolUseBlock):
                        name, args = b.name, b.input or {}
                        if name in AGENT_TOOLS:
                            entry = {
                                "id": b.id,
                                "type": args.get("subagent_type") or "agent",
                                "description": args.get("description", ""),
                                "brief": args.get("prompt", ""),
                                "status": "running",
                                "report": "",
                            }
                            by_id[b.id] = entry
                            result.agents.append(entry)
                            emit("agent_start", f"{entry['type']}: {entry['description']}", who)
                        elif name == "WebSearch":
                            q = str(args.get("query", ""))
                            result.searches.append({"query": q, "agent": who})
                            emit("search", f"searching “{q}”", who)
                        elif name == "WebFetch":
                            url = str(args.get("url", ""))
                            result.pages.append({"url": url, "agent": who})
                            emit("fetch", f"reading {_domain(url)}", who)
                        elif name.startswith("mcp__market__"):
                            short = name.rsplit("__", 1)[-1]
                            label = _TOOL_LABELS.get(short, lambda a: short)(args)
                            emit("tool", label, who)
                    elif isinstance(b, TextBlock) and parent is None and b.text.strip():
                        lead_texts.append(b.text)
            elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for b in msg.content:
                    if isinstance(b, ToolResultBlock) and b.tool_use_id in by_id:
                        entry = by_id[b.tool_use_id]
                        text = _result_text(b.content)
                        was = entry["status"]
                        if b.tool_use_id in cap.denied_ids:
                            entry["status"] = "denied"
                        elif not b.is_error and text.startswith(_ASYNC_LAUNCH):
                            continue  # ran in the background anyway: the task messages finish it
                        elif b.is_error and b.tool_use_id not in ran:
                            # Turned down before it ran (e.g. the CLI's 4-at-once limit):
                            # it used no run, so the cap gets it back.
                            entry["status"] = "not started"
                            entry["report"] = text[:4000]
                            cap.refund(b.tool_use_id)
                        else:
                            entry["status"] = "error" if b.is_error else "done"
                            if len(text) >= len(entry["report"]):
                                entry["report"] = text[:4000]
                        if was == "running":  # the task messages may have settled it already
                            emit("agent_done", f"{entry['type']} {entry['status']}", entry["type"])
            elif isinstance(msg, SystemMessage):
                if _field(msg, "subtype") == "task_started":
                    tid, tuid = _field(msg, "task_id"), _field(msg, "tool_use_id")
                    if tid and tuid:
                        task_tool[tid] = tuid
                    if tuid:
                        ran.add(tuid)
                done = _task_finished(msg, task_tool)
                if done is not None and done[0] in by_id and by_id[done[0]]["status"] == "running":
                    entry = by_id[done[0]]
                    entry["status"], report = done[1], done[2]
                    entry["report"] = report[:4000] or entry["report"]
                    emit("agent_done", f"{entry['type']} {entry['status']}", entry["type"])
            elif isinstance(msg, ResultMessage):
                final = msg
                result.segments.append({
                    "subtype": msg.subtype,
                    "cost_usd": msg.total_cost_usd,
                    "duration_ms": msg.duration_ms,
                    "num_turns": msg.num_turns,
                })
    except Exception as e:
        # A failed run yields its ResultMessage first, then the SDK raises
        # ResultError when the CLI exits non-zero: the result says why.
        # Without a result (CLI missing, network...) the exception is all we have.
        run_exc = e
    else:
        run_exc = None

    result.duration_ms = recorded_ms or int((time.monotonic() - started) * 1000)
    result.agent_runs = cap.allowed
    result.agent_denied = len(cap.denied_ids)
    for entry in result.agents:
        if entry["status"] == "running":
            entry["status"] = "cut off"

    if final is not None:
        # A run whose agents went to the background ends in several results
        # (the lead wakes once per finished agent). Their cost is cumulative;
        # the wall clock above is the run's real duration.
        result.session_id = final.session_id
        result.cost_usd = max(float(seg["cost_usd"] or 0.0) for seg in result.segments)
        result.num_turns = sum(int(seg["num_turns"] or 0) for seg in result.segments)
        result.usage = dict(final.usage or {})
        result.model_usage = {k: dict(v) for k, v in (final.model_usage or {}).items()}
        sub = final.subtype or ""
        if sub == "success" and not final.is_error:
            result.status = "success"
        elif "budget" in sub:
            result.status = "budget"
        elif "max_turns" in sub:
            result.status = "max_turns"
        else:
            result.status = "error"
            result.error = "; ".join(final.errors or []) or final.result or sub
    elif run_exc is not None:
        result.error = f"{type(run_exc).__name__}: {run_exc}"
        if stderr_tail:
            result.error += "\n" + "\n".join(stderr_tail[-8:])
    else:
        result.error = "The research run ended without a result."

    if result.status == "success":
        answer = final.result or (lead_texts[-1] if lead_texts else "")
    elif result.status in ("budget", "max_turns"):
        answer = lead_texts[-1] if lead_texts else ""   # what the lead had so far
    else:
        answer = ""
    result.answer = (answer or "").strip()
    if recording is not None and final is not None:
        _save_cassette(cfg, question, result, recording, cap)
    return result


async def _live(query, prompt: str, options):
    async for msg in query(prompt=prompt, options=options):
        yield msg


async def _replay(messages: list[dict], speed: float):
    """Yield recorded SDK messages, paced like the original run divided by `speed`."""
    prev = 0.0
    for m in messages:
        t = float(m.get("t") or 0.0)
        if speed > 0 and t > prev:
            await asyncio.sleep((t - prev) / speed)
        prev = max(prev, t)
        yield cassettes.load_message(m["msg"])


async def _record(stream, sink: list[dict], started: float):
    """Pass messages through, keeping each with its arrival time."""
    async for msg in stream:
        sink.append({"t": round(time.monotonic() - started, 3), "msg": cassettes.dump_message(msg)})
        yield msg


def _save_cassette(cfg: ResearchConfig, question: str, result: ResearchResult,
                   recording: list[dict], cap: AgentRunCap) -> None:
    try:
        cassettes.save(cassettes.cassette_path(question, cfg.record_dir), {
            "format": cassettes.FORMAT,
            "question": question,
            "recorded": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "model": result.model,
            "budget_usd": cfg.budget_usd,
            "agent_runs": cap.allowed,
            "denied_ids": sorted(cap.denied_ids),
            "result": {
                "status": result.status, "cost_usd": round(result.cost_usd, 4),
                "duration_ms": result.duration_ms, "agents": 1 + cap.allowed,
                "agent_denied": len(cap.denied_ids), "fact_checked": result.fact_checked,
                "searches": len(result.searches), "pages": len(result.pages),
            },
            "records": [cassettes.jsonable(r) for r in result.records],
            "messages": recording,
        })
    except Exception:
        pass  # a failed save must not lose the answer


def run_research_sync(
    question: str,
    cfg: ResearchConfig,
    *,
    on_event: Callable[[ResearchEvent], None] | None = None,
    resume: str | None = None,
) -> ResearchResult:
    """Blocking wrapper for Streamlit and the command line."""
    coro = run_research(question, cfg, on_event=on_event, resume=resume)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # This thread already runs an event loop: run the research on a fresh one.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def sdk_available() -> bool:
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError:
        return False
    return True


__all__ = [
    "AgentRunCap", "ResearchConfig", "ResearchEvent", "ResearchResult",
    "build_options", "run_research", "run_research_sync", "sdk_available",
]

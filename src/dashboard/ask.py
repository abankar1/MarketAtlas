"""Conversational query tab for MarketAtlas — Layer 3 'Ask' tab."""
from __future__ import annotations

import datetime as dt
import os
import sys
import threading
import time

import pandas as pd
import streamlit as st


# Developer-only affordances (e.g. "Clear AI cache") are hidden from end
# users by default. Same convention as .streamlit/config.toml's
# `toolbarMode = "minimal"` — operators opt back in via the env var:
#
#   STREAMLIT_CLIENT_TOOLBAR_MODE=developer streamlit run src/dashboard/app.py
_DEVELOPER_MODE = os.environ.get("STREAMLIT_CLIENT_TOOLBAR_MODE") == "developer"

from src.ai.cache import (
    cache_stats,
    clear_all as clear_ai_cache,
    lookup_ai_sql,
    lookup_route,
    store_ai_sql,
    store_route_miss,
    store_route_research,
    store_route_template,
)
from src.ai.client import AIClient, AIClientError
from src.ai.intent_router import RoutedTemplate, RoutingMiss, RoutingResearch, route
from src.ai.narrate import summarize as narrate_result
from src.ai.nl_to_sql import (
    CannotAnswerError,
    GeneratedQuery,
    GenerationError,
    extract_single_ticker,
    generate_sql,
)
from src.ai.query_templates import TEMPLATES, TemplateError, render
from src.db.readonly import (
    ExecutionError,
    QueryTimeoutError,
    UnsafeSQLError,
    execute_safe,
    validate_sql,
)
from src.db.repositories import log_nl_query, log_usage_event
from src.dashboard.ask_charts import build_answer_chart
from src.dashboard.ask_research import (
    log_research,
    looks_like_why,
    outcome_for,
    render_research_entry,
    render_thinking,
    run_with_progress,
)
from src.dashboard.data import fetch_index_overlap
from src.dashboard.research_limits import ResearchLimits, visitor_key


# Question limits. The app is public and every question can cost Anthropic
# calls, so each browser session gets a rolling hourly cap and the whole
# server a daily one (counted in-process; resets on restart).
_SESSION_LIMIT_PER_HOUR = 20
_DAILY_LIMIT = 300
_daily_lock = threading.Lock()
_daily_count: dict[str, int] = {}


def _check_limits() -> str | None:
    """Count one question; return a message if it is over a limit."""
    now = time.time()
    times = [t for t in st.session_state.get("_ask_times", []) if now - t < 3600]
    if len(times) >= _SESSION_LIMIT_PER_HOUR:
        wait = int((3600 - (now - times[0])) // 60) + 1
        st.session_state["_ask_times"] = times
        return (
            f"You've asked {_SESSION_LIMIT_PER_HOUR} questions in the last hour. "
            f"Please try again in about {wait} minute{'s' if wait != 1 else ''}."
        )
    today = dt.date.today().isoformat()
    with _daily_lock:
        if today not in _daily_count:
            _daily_count.clear()          # drop earlier days
            _daily_count[today] = 0
        if _daily_count[today] >= _DAILY_LIMIT:
            return "Ask AI has reached today's question limit. Please try again tomorrow."
        _daily_count[today] += 1
    times.append(now)
    st.session_state["_ask_times"] = times
    return None


# Live research runs cost far more than everyday questions (up to the
# per-question budget, usually $0.30-1.10), so they have their own limits:
# per visitor and per server each day, and how many run at once
# (research_limits.py). Replays of recorded runs are free and don't count.
_research_limits = ResearchLimits()


def _visitor(client_ip_header: str) -> str:
    """Who to count a research run against: the visitor's IP, else this session."""
    ip = None
    if client_ip_header:
        try:
            ip = st.context.headers.get(client_ip_header)
        except Exception:      # no browser request behind this run
            ip = None
    return visitor_key(ip, st.session_state.get("_session_id"))


# Index dropdown label → membership column in fetch_index_overlap.
_INDEX_MEMBER_COL = {
    "S&P 500": "in_sp500", "NASDAQ-100": "in_nasdaq100", "Dow 30": "in_dow30",
}


def _open_in_stock_detail(symbol: str, db_url: str) -> None:
    """Button callback: switch to Stock Detail with `symbol` selected."""
    st.session_state["detail_selected_ticker"] = symbol
    st.session_state["detail_chart_mode"] = "Candlestick"
    # Stock Detail lists the selected index only; widen it if needed.
    col = _INDEX_MEMBER_COL.get(st.session_state.get("index_choice", ""))
    if col:
        try:
            overlap = fetch_index_overlap(db_url)
            member = overlap.loc[overlap["symbol"] == symbol, col]
            if member.empty or not bool(member.iloc[0]):
                st.session_state["index_choice"] = "All indexes"
        except Exception:
            st.session_state["index_choice"] = "All indexes"
    st.session_state["active_tab"] = "Stock Detail"
    st.session_state["_scroll_top_pending"] = True
    log_usage_event(
        db_url,
        session_id=st.session_state.get("_session_id", "unknown"),
        event_type="tab_change",
        from_tab="Ask AI",
        to_tab="Stock Detail",
    )


def _ask_followup(question: str) -> None:
    st.session_state["_ask_pending_example"] = question


def _ask_research(question: str) -> None:
    """Research mode: re-ask a question the data couldn't answer, as research."""
    st.session_state["_ask_pending_example"] = question
    st.session_state["_ask_force_research"] = True


# Desktop sees the full sentence-form examples — fits two columns at
# breathing-room width, doubles as a hint of how the AI handles natural
# phrasing. Mobile gets a tighter set of four shorter labels because at
# 375px wide the long ones wrap to two lines and eat the viewport before
# any answer renders. Both lists are rendered server-side; CSS in
# render_ask_tab() hides the wrong set per viewport.
EXAMPLE_QUESTIONS_DESKTOP = [
    "How are the Magnificent 7 stocks performing over the past month?",
    "What are the biggest Information Technology decliners over the last 30 days?",
    "Which sectors are holding up best over the past month?",
    "How far is NVDA trading below its 52-week high?",
    "How have the new NASDAQ-100 additions CRWV, NBIS and ALAB done over the past 3 months?",
    "Which S&P 500 stocks hit a new 52-week low in the past week?",
]

EXAMPLE_QUESTIONS_MOBILE = [
    "Magnificent 7 performance this month",
    "Biggest tech decliners in the last 30 days",
    "NVDA vs its 52-week high",
    "S&P 500 stocks at new 52-week lows this week",
]


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _truncate(s: str, n: int = 100) -> str:
    s = s.replace("\n", " ").replace("\r", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def _log_summary(
    question: str,
    *,
    model: str,
    status: str,                       # success | cannot_answer | unsafe | timeout | execution | generation | ai_error
    path: str | None = None,           # template | ai_sql
    cached: bool = False,
    template: str | None = None,
    rows: int | None = None,
    duration_ms: int | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    detail: str | None = None,
) -> None:
    """
    One-line stderr summary per Ask query — every relevant field on one row
    so grepping for a single question's full lifecycle is straightforward
    even when many sessions interleave concurrently.

    Example:
      [ask] 2026-05-06T09:32:58 status=success path=template tmpl=cross_index_membership
            cached=true rows=8 ms=24 tokens=0/0 q='Which stocks appear in all three indices?'

    Full LLM response + bound params live in public.nl_queries — this log
    is for at-a-glance triage, not full audit.
    """
    parts = [f"[ask] {_now()}", f"status={status}"]
    if path:
        parts.append(f"path={path}")
    if template:
        parts.append(f"tmpl={template}")
    parts.append(f"cached={'true' if cached else 'false'}")
    if rows is not None:
        parts.append(f"rows={rows}")
    if duration_ms is not None:
        parts.append(f"ms={duration_ms}")
    parts.append(f"tokens={input_tokens}/{output_tokens}")
    parts.append(f"model={model}")
    if detail:
        parts.append(f"detail='{_truncate(detail, 120)}'")
    parts.append(f"q='{_truncate(question, 100)}'")
    print(" ".join(parts), file=sys.stderr, flush=True)


def _attach_narrative(
    outcome: dict,
    ai_client: AIClient,
    question: str,
    *,
    last_ticker: str | None = None,
    recent_turns: tuple | list | None = None,
    research: bool = False,
) -> dict:
    """
    Best-effort one-liner summary attached to a successful outcome. Mutates
    and returns the same dict so callers can `return _attach_narrative(...)`
    inline. Failures (API down, empty rows beyond the empty handling in
    narrate.summarize) leave the outcome unchanged.

    `last_ticker` is the prior conversational anchor — passed through so
    the narrator can resolve "it" / "that stock" even when the SQL result
    columns don't include the symbol.

    `recent_turns` is the multi-turn transcript so the narrator can write
    follow-ups that reference earlier results coherently.
    """
    if not outcome.get("ok"):
        return outcome
    r = outcome.get("result")
    if r is None:
        return outcome
    narration = narrate_result(
        ai_client, question, r.columns, r.rows,
        last_ticker=last_ticker, recent_turns=recent_turns, research=research,
    )
    if narration is None:
        return outcome
    text, tokens, followups = narration
    outcome["narrative"] = text
    outcome["narrative_tokens"] = tokens
    outcome["followups"] = list(followups)
    return outcome


def _run_query(
    question: str,
    ai_client: AIClient,
    db_url_readonly: str,
    db_url: str,
    *,
    last_ticker: str | None = None,
    recent_turns: tuple | list | None = None,
    session_id: str | None = None,
    research_mode: bool = False,
) -> dict:
    """
    Route → render → execute, with the AI-SQL flow as the fallback path.

    research_mode (local research setup only): the router may answer
    "needs research", returned as {"ok": False, "kind": "research"} for the
    caller to hand to the research team; follow-ups may include "why"
    questions.

    `recent_turns` is the conversational memory window — passed all the
    way down to router / nl-to-sql / narrate prompts and folded into all
    cache keys so referential follow-ups resolve and cache correctly.

    Returns a result dict for rendering. Never raises — all exceptions are
    converted into result dicts so the UI can render them.
    """
    from src.ai.memory import transcript_hash as _hash_turns

    # 1. Consult the route cache. A hit means we've already paid for this
    # routing decision recently — no API call needed. The actual SQL still
    # runs against the current DB state, so daily data changes are picked up.
    model_id = ai_client.model
    t_hash = _hash_turns(recent_turns)
    mode = "research" if research_mode else ""
    route_hit = lookup_route(
        question, model_id, last_ticker=last_ticker, transcript_hash=t_hash,
        mode=mode,
    )
    routed_from_cache = False

    if route_hit is not None:
        routed_from_cache = True
        if route_hit.kind == "research":
            return {"ok": False, "kind": "research", "msg": ""}
        if route_hit.kind == "template":
            routing = RoutedTemplate(
                name=route_hit.name,
                params=route_hit.params or {},
                raw_response="<cache>",
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                cache_creation_tokens=0,
            )
        else:
            routing = RoutingMiss(
                raw_response="<cache>",
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                cache_creation_tokens=0,
            )
    else:
        try:
            routing = route(
                ai_client, question,
                last_ticker=last_ticker, recent_turns=recent_turns,
                research=research_mode,
            )
        except GenerationError as e:
            _log_summary(
                question, model=model_id, status="generation_error",
                path="template", detail=f"router: {e}",
            )
            log_nl_query(
                db_url, question=question, status="generation_error",
                error_message=f"router: {e}", path="template",
            
                session_id=session_id,
            )
            return {"ok": False, "kind": "generation", "msg": f"router: {e}"}
        except AIClientError as e:
            _log_summary(
                question, model=model_id, status="ai_error",
                path="template", detail=f"router: {e}",
            )
            log_nl_query(
                db_url, question=question, status="generation_error",
                error_message=f"router: {e}", path="template",
            
                session_id=session_id,
            )
            return {"ok": False, "kind": "ai_error", "msg": f"router: {e}"}

        # Cache the successful routing decision (including a deliberate miss
        # — re-asking the same out-of-template question shouldn't burn another
        # router call).
        if isinstance(routing, RoutingResearch):
            store_route_research(
                question, model_id,
                last_ticker=last_ticker, transcript_hash=t_hash,
            )
            _log_summary(
                question, model=model_id, status="research", path="research",
                input_tokens=routing.input_tokens, output_tokens=routing.output_tokens,
            )
            return {"ok": False, "kind": "research", "msg": ""}
        if isinstance(routing, RoutedTemplate):
            store_route_template(
                question, model_id, routing.name, routing.params,
                last_ticker=last_ticker, transcript_hash=t_hash, mode=mode,
            )
        else:
            store_route_miss(
                question, model_id,
                last_ticker=last_ticker, transcript_hash=t_hash, mode=mode,
            )

    if isinstance(routing, RoutedTemplate):
        try:
            sql, bound = render(routing.name, routing.params)
            result = execute_safe(db_url_readonly, sql, bound_params=bound)
            log_nl_query(
                db_url,
                question=question,
                generated_sql=sql,
                status="success",
                row_count=result.row_count,
                duration_ms=result.duration_ms,
                input_tokens=routing.input_tokens,
                output_tokens=routing.output_tokens,
                cache_read_tokens=routing.cache_read_tokens,
                cache_creation_tokens=routing.cache_creation_tokens,
                path="template",
                template_name=routing.name,
                template_params=routing.params,
                from_cache=routed_from_cache,
                raw_response=routing.raw_response,
            
                session_id=session_id,
            )
            _log_summary(
                question, model=model_id, status="success", path="template",
                template=routing.name, cached=routed_from_cache,
                rows=result.row_count, duration_ms=result.duration_ms,
                input_tokens=routing.input_tokens, output_tokens=routing.output_tokens,
            )
            return _attach_narrative({
                "ok": True,
                "via": "template",
                "template_name": routing.name,
                "template_params": routing.params,
                "from_cache": routed_from_cache,
                "sql": sql,
                "result": result,
                "tokens": {
                    "input": routing.input_tokens,
                    "output": routing.output_tokens,
                    "cache_read": routing.cache_read_tokens,
                    "cache_creation": routing.cache_creation_tokens,
                },
            }, ai_client, question,
            last_ticker=last_ticker, recent_turns=recent_turns,
            research=research_mode)
        except TemplateError as e:
            # Param mismatch from the router (e.g. unknown sector). Don't
            # fall through to AI-SQL — the model already chose this template,
            # so it understood the question; the parameter extraction is
            # what failed. Surface it clearly.
            _log_summary(
                question, model=model_id, status="unsafe", path="template",
                template=routing.name, cached=routed_from_cache,
                detail=f"template params: {e}",
                input_tokens=routing.input_tokens, output_tokens=routing.output_tokens,
            )
            log_nl_query(
                db_url, question=question, status="unsafe_sql",
                error_message=f"template params: {e}",
                template_name=routing.name,
                template_params=routing.params,
                path="template",
                input_tokens=routing.input_tokens,
                output_tokens=routing.output_tokens,
                cache_read_tokens=routing.cache_read_tokens,
                cache_creation_tokens=routing.cache_creation_tokens,
                from_cache=routed_from_cache,
                raw_response=routing.raw_response,
            
                session_id=session_id,
            )
            return {
                "ok": False,
                "kind": "unsafe",
                "msg": f"Template '{routing.name}' got invalid params: {e}",
            }
        except QueryTimeoutError as e:
            _log_summary(
                question, model=model_id, status="timeout", path="template",
                template=routing.name, cached=routed_from_cache,
                input_tokens=routing.input_tokens, output_tokens=routing.output_tokens,
            )
            log_nl_query(
                db_url, question=question, generated_sql=sql, status="timeout",
                error_message=str(e), path="template", template_name=routing.name,
                template_params=routing.params,
                from_cache=routed_from_cache,
                raw_response=routing.raw_response,
            
                session_id=session_id,
            )
            return {"ok": False, "kind": "timeout", "msg": str(e), "sql": sql}
        except ExecutionError as e:
            _log_summary(
                question, model=model_id, status="execution", path="template",
                template=routing.name, cached=routed_from_cache,
                detail=str(e),
                input_tokens=routing.input_tokens, output_tokens=routing.output_tokens,
            )
            log_nl_query(
                db_url, question=question, generated_sql=sql, status="execution_error",
                error_message=str(e), path="template", template_name=routing.name,
                template_params=routing.params,
                from_cache=routed_from_cache,
                raw_response=routing.raw_response,
            
                session_id=session_id,
            )
            return {"ok": False, "kind": "execution", "msg": str(e), "sql": sql}

    # routing is a RoutingMiss — fall through to free-form AI-SQL generation.
    router_tokens = {
        "input": routing.input_tokens,
        "output": routing.output_tokens,
        "cache_read": routing.cache_read_tokens,
        "cache_creation": routing.cache_creation_tokens,
    }

    generated: GeneratedQuery | None = None
    sql_from_cache = False
    try:
        # 1. Generate (or pull from cache)
        cached_sql = lookup_ai_sql(
            question, model_id, last_ticker=last_ticker, transcript_hash=t_hash,
        )
        if cached_sql is not None:
            sql_from_cache = True
            # Synthesise a GeneratedQuery so downstream logging is uniform.
            generated = GeneratedQuery(
                sql=cached_sql,
                raw_response="<cache>",
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                cache_creation_tokens=0,
            )
        else:
            generated = generate_sql(
                ai_client, question,
                last_ticker=last_ticker, recent_turns=recent_turns,
            )
            store_ai_sql(
                question, model_id, generated.sql,
                last_ticker=last_ticker, transcript_hash=t_hash,
            )

        # 2. Validate (cheap; do this even on cache hits — the cached SQL
        # was validated before being stored, but a future schema/validator
        # change shouldn't let stale unsafe SQL through).
        safe_sql = validate_sql(generated.sql)

        # 3. Execute
        result = execute_safe(db_url_readonly, safe_sql)

        # An AI-SQL run is "from cache" only if BOTH the routing miss and the
        # SQL itself were cached — otherwise we paid for at least one API call.
        ai_sql_fully_cached = routed_from_cache and sql_from_cache

        # 4. Log success
        log_nl_query(
            db_url,
            question=question,
            generated_sql=safe_sql,
            status="success",
            row_count=result.row_count,
            duration_ms=result.duration_ms,
            input_tokens=generated.input_tokens + router_tokens["input"],
            output_tokens=generated.output_tokens + router_tokens["output"],
            cache_read_tokens=generated.cache_read_tokens + router_tokens["cache_read"],
            cache_creation_tokens=generated.cache_creation_tokens + router_tokens["cache_creation"],
            path="ai_sql",
            from_cache=ai_sql_fully_cached,
            raw_response=generated.raw_response,
        
                session_id=session_id,
            )
        _log_summary(
            question, model=model_id, status="success", path="ai_sql",
            cached=ai_sql_fully_cached,
            rows=result.row_count, duration_ms=result.duration_ms,
            input_tokens=generated.input_tokens + router_tokens["input"],
            output_tokens=generated.output_tokens + router_tokens["output"],
        )
        return _attach_narrative({
            "ok": True,
            "via": "ai_sql",
            "from_cache": ai_sql_fully_cached,
            "sql": safe_sql,
            "result": result,
            "generated": generated,
            "tokens": {
                "input": generated.input_tokens + router_tokens["input"],
                "output": generated.output_tokens + router_tokens["output"],
                "cache_read": generated.cache_read_tokens + router_tokens["cache_read"],
                "cache_creation": generated.cache_creation_tokens + router_tokens["cache_creation"],
            },
        }, ai_client, question,
        last_ticker=last_ticker, recent_turns=recent_turns,
        research=research_mode)

    except CannotAnswerError as e:
        _log_summary(
            question, model=model_id, status="cannot_answer", path="ai_sql",
            cached=sql_from_cache, detail=e.detail or str(e),
            input_tokens=generated.input_tokens if generated else 0,
            output_tokens=generated.output_tokens if generated else 0,
        )
        log_nl_query(
            db_url,
            question=question,
            generated_sql=generated.sql if generated else None,
            status="cannot_answer",
            error_message=e.detail or str(e),
            input_tokens=generated.input_tokens if generated else 0,
            output_tokens=generated.output_tokens if generated else 0,
            cache_read_tokens=generated.cache_read_tokens if generated else 0,
            cache_creation_tokens=generated.cache_creation_tokens if generated else 0,
            path="ai_sql",
            from_cache=sql_from_cache,
            raw_response=generated.raw_response if generated else None,
        
                session_id=session_id,
            )
        return {
            "ok": False, "kind": "cannot_answer", "msg": e.detail or str(e),
            "can_research": research_mode,
        }

    except UnsafeSQLError as e:
        _log_summary(
            question, model=model_id, status="unsafe", path="ai_sql",
            cached=sql_from_cache, detail=f"unsafe_sql: {e}",
            input_tokens=generated.input_tokens if generated else 0,
            output_tokens=generated.output_tokens if generated else 0,
        )
        log_nl_query(
            db_url,
            question=question,
            generated_sql=generated.sql if generated else None,
            status="unsafe_sql",
            error_message=str(e),
            input_tokens=generated.input_tokens if generated else 0,
            output_tokens=generated.output_tokens if generated else 0,
            path="ai_sql",
            from_cache=sql_from_cache,
            raw_response=generated.raw_response if generated else None,
        
                session_id=session_id,
            )
        return {
            "ok": False,
            "kind": "unsafe",
            "msg": str(e),
            "sql": generated.sql if generated else None,
        }

    except QueryTimeoutError as e:
        _log_summary(
            question, model=model_id, status="timeout", path="ai_sql",
            cached=sql_from_cache,
            input_tokens=generated.input_tokens if generated else 0,
            output_tokens=generated.output_tokens if generated else 0,
        )
        log_nl_query(
            db_url,
            question=question,
            generated_sql=generated.sql if generated else None,
            status="timeout",
            error_message=str(e),
            path="ai_sql",
            from_cache=sql_from_cache,
            raw_response=generated.raw_response if generated else None,
        
                session_id=session_id,
            )
        return {
            "ok": False,
            "kind": "timeout",
            "msg": str(e),
            "sql": generated.sql if generated else None,
        }

    except GenerationError as e:
        _log_summary(
            question, model=model_id, status="generation_error", path="ai_sql",
            detail=str(e),
        )
        log_nl_query(
            db_url, question=question, status="generation_error",
            error_message=str(e), path="ai_sql",
        
                session_id=session_id,
            )
        return {"ok": False, "kind": "generation", "msg": str(e)}

    except AIClientError as e:
        _log_summary(
            question, model=model_id, status="ai_error", path="ai_sql",
            detail=str(e),
        )
        log_nl_query(
            db_url, question=question, status="generation_error",
            error_message=str(e), path="ai_sql",
        
                session_id=session_id,
            )
        return {"ok": False, "kind": "ai_error", "msg": str(e)}

    except ExecutionError as e:
        _log_summary(
            question, model=model_id, status="execution", path="ai_sql",
            cached=sql_from_cache, detail=str(e),
            input_tokens=generated.input_tokens if generated else 0,
            output_tokens=generated.output_tokens if generated else 0,
        )
        log_nl_query(
            db_url,
            question=question,
            generated_sql=generated.sql if generated else None,
            status="execution_error",
            error_message=str(e),
            path="ai_sql",
            from_cache=sql_from_cache,
            raw_response=generated.raw_response if generated else None,
        
                session_id=session_id,
            )
        return {
            "ok": False,
            "kind": "execution",
            "msg": str(e),
            "sql": generated.sql if generated else None,
        }


def render_ask_tab(
    ai_client: AIClient | None,
    db_url_readonly: str | None,
    db_url: str,
    *,
    research=None,
    local_issue: str | None = None,
    client_ip_header: str = "",
) -> None:
    """
    Render the Ask tab. Entry point called from app.py.

    research: a src.research.orchestrator.ResearchConfig when research mode
    is on, else None. local_issue: what's wrong with the local model server,
    if anything. client_ip_header: the header the reverse proxy puts the
    visitor's IP in, so research limits count visitors rather than sessions.
    """

    # ---- Configuration check ----
    if ai_client is None:
        st.warning(
            "The Ask tab requires `anthropic_api_key` in configuration.json. "
            "Restart the dashboard after adding it."
        )
        return
    if not db_url_readonly:
        st.warning(
            "The Ask tab requires `db_url_readonly` in configuration.json. "
            "See the README for setup steps."
        )
        return

    # ---- Session state init ----
    if "ask_history" not in st.session_state:
        st.session_state.ask_history = []  # chronological: oldest first, newest last
    if "_ask_pending_example" not in st.session_state:
        st.session_state["_ask_pending_example"] = None
    if "ask_last_ticker" not in st.session_state:
        # Carries forward the single ticker (if any) referenced by the previous
        # successful query, so a follow-up like "what about volume?" can resolve
        # without the user retyping the symbol. Cleared on history clear.
        st.session_state.ask_last_ticker = None
    if "ask_recent_turns" not in st.session_state:
        # Sliding window of recent ConversationTurn entries (oldest first,
        # newest last). Capped at MAX_TURNS in the push logic below. Folded
        # into router/SQL/narrate prompts so referential follow-ups like
        # "their names" or "drop the bottom 3" resolve when last_ticker
        # alone isn't enough (multi-stock previous results clear it).
        st.session_state.ask_recent_turns = []
    if "ask_research_session" not in st.session_state:
        # Research follow-ups continue the same agent conversation.
        st.session_state.ask_research_session = None

    # ---- Recorded research runs (local research mode) ----
    # "Use recorded runs" answers research questions from cassettes
    # (tests/cassettes/research): the same progress, answer, data and trail,
    # replayed with no Claude, database or Marketaux calls. It starts on when
    # research_replay is set, and stays on when there is no API key to go live.
    recordings: list[dict] = []
    replaying = False
    if research is not None:
        import dataclasses

        from src.research import cassettes

        recordings = [r for r in cassettes.shelf() if r.get("question")]
        can_go_live = bool(research.api_key and research.db_url_readonly)
        if "ask_use_recordings" not in st.session_state or not can_go_live:
            st.session_state.ask_use_recordings = bool(research.replay_dir) or not can_go_live
        replaying = bool(st.session_state.ask_use_recordings)
        research = dataclasses.replace(
            research,
            replay_dir=(research.replay_dir or str(cassettes.DEFAULT_DIR)) if replaying else None,
            replay_speed=(research.replay_speed or 4.0) if replaying else research.replay_speed,
            record_dir=None if replaying else research.record_dir,
        )
    if "_ask_scroll_pending" not in st.session_state:
        # One-shot flag — set right before st.rerun() when a new query has
        # been appended, consumed on the next render to emit a scrollIntoView
        # call so the user lands on the freshly-added answer rather than
        # wherever the previous scroll position left them.
        st.session_state["_ask_scroll_pending"] = False

    # ---- Scope disclaimer ----
    # Welcome-banner pattern — sits at the top of the tab where users
    # naturally look for context. Scrolls away as conversation grows
    # so it never crowds the input. Same on desktop and mobile.
    st.caption(
        "📊 Explore **daily historical price + volume** data across the "
        "S&P 500, NASDAQ-100, and Dow 30 — built for market analysis and "
        "trend exploration, not forecasting future performance."
    )
    if local_issue:
        st.warning(local_issue)
    if research is not None and replaying:
        st.caption(
            f"🔎 Research mode, **recorded runs**: questions about **why** something "
            f"moved replay one of {len(recordings)} recorded research-team runs "
            "(no Claude calls, no cost). Pick one below, or turn off "
            "**Use recorded runs** to ask the team live."
        )
    elif research is not None:
        st.caption(
            f"🔎 Research mode: everyday questions run on {ai_client.label}. "
            "Questions about **why** something moved go to a team of Claude "
            "agents that searches the web (usually \\$0.30–1.10 and 1–3 minutes; "
            f"capped at \\${research.budget_usd:.2f} per question; "
            f"{research.daily_limit} a day across all visitors). Turn on "
            "**Deep research** to send any question to the team."
        )

    # ---- Research switches, at the top so they're seen first ----
    if research is not None:
        with st.container(horizontal=True, key="ask_research_switches"):
            st.toggle(
                "Deep research",
                key="ask_deep_research",
                help=(
                    "Send every question to the research team, a group of AI "
                    "agents that reads the news and checks its facts, not just "
                    "the ones asking why something moved."
                ),
            )
            st.toggle(
                "Use recorded runs",
                key="ask_use_recordings",
                disabled=not (research.api_key and research.db_url_readonly),
                help=(
                    "Answer research questions from recorded runs of the agent "
                    "team instead of running it live: free, and the same as "
                    "when it was recorded. Questions with no recording say so."
                ),
            )

    # ---- Example chips — click to run immediately ----
    # chat_input doesn't accept programmatic prefill, so a chip click sets a
    # "pending example" sentinel that we run later in the function (after
    # chat_input has rendered).
    #
    # Both desktop and mobile chip sets are rendered, then CSS hides the
    # wrong one per viewport. Streamlit can't gate render on viewport
    # width server-side; both sets in the DOM costs ~10 hidden buttons
    # (negligible) but means no flash-of-wrong-set on first paint because
    # the @media rule is in <head> before the chips parse.
    # Streamlit wraps each st.markdown call in
    # stVerticalBlock > stElementContainer > stMarkdown — note the
    # stElementContainer layer that sits between the container's
    # stVerticalBlock and the stMarkdown. Selectors below thread through
    # both layers so :has() locks onto the container's own
    # stVerticalBlock and not the outer tab block (which would hide the
    # entire Ask AI tab).
    st.markdown(
        """
        <style>
        /* Chat-style "AI is thinking" indicator — three pulsing dots
           that replace the default st.spinner while the AI roundtrip
           runs. Pure CSS animation keeps the dots moving smoothly even
           though Streamlit's script is blocked on the network call. */
        .ask-thinking {
          display: flex;
          align-items: center;
          gap: 0.35rem;
          padding: 0.2rem 0;
        }
        .ask-thinking-dot {
          width: 7px;
          height: 7px;
          border-radius: 50%;
          background: #ff4b4b;
          animation: ask-thinking-pulse 1.4s infinite ease-in-out both;
        }
        .ask-thinking-dot:nth-child(1) { animation-delay: -0.32s; }
        .ask-thinking-dot:nth-child(2) { animation-delay: -0.16s; }
        @keyframes ask-thinking-pulse {
          0%, 80%, 100% { transform: scale(0); opacity: 0.35; }
          40%           { transform: scale(1); opacity: 1; }
        }
        .ask-thinking-text {
          color: rgba(0, 0, 0, 0.55);
          font-size: 0.85rem;
          font-style: italic;
          margin-left: 0.35rem;
        }

        /* Hide mobile chip set on screens >640px wide */
        @media (min-width: 641px) {
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-examples-mobile]
          ) {
            display: none !important;
          }
        }
        /* Hide desktop chip set on screens ≤640px wide */
        @media (max-width: 640px) {
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-examples-desktop]
          ) {
            display: none !important;
          }
          /* Heading rendered inline with the marker DIV — bold, tight
             margin so it doesn't add extra space above the chip stack. */
          .ask-examples-mobile-heading {
            font-weight: 600;
            font-size: 0.95rem;
            margin: 0 0 0.35rem 0;
          }
          /* Tighten the mobile chip buttons — Streamlit's default
             padding leaves chips ~40px tall, which still adds up across
             four rows. Squeeze padding + zero the inner <p> margin so
             the chip hugs its label. */
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-examples-mobile]
          ) button,
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-clear-history]
          ) button {
            padding: 0.2rem 0.6rem !important;
            min-height: 0 !important;
          }
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-examples-mobile]
          ) button p,
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-clear-history]
          ) button p {
            margin: 0 !important;
            line-height: 1.3 !important;
          }
          /* Tighten vertical spacing between sequential chip buttons in
             the mobile stack. Streamlit's stElementContainer adds default
             margin between siblings; reduce it inside the mobile chip
             container so the four chips sit close together. */
          [data-testid="stVerticalBlock"]:has(
            > [data-testid="stElementContainer"]
              > [data-testid="stMarkdown"] [data-ask-examples-mobile]
          ) > [data-testid="stElementContainer"] {
            margin-bottom: 0.25rem !important;
          }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    # Desktop chip set — long sentence-form examples in 2 columns.
    with st.container():
        st.markdown(
            '<div data-ask-examples-desktop="true"></div>',
            unsafe_allow_html=True,
        )
        st.markdown("**Example questions:**")
        chip_cols = st.columns(2)
        for i, ex in enumerate(EXAMPLE_QUESTIONS_DESKTOP):
            with chip_cols[i % 2]:
                if st.button(ex, key=f"ask_ex_d_{i}", width="stretch"):
                    st.session_state["_ask_pending_example"] = ex
                    st.rerun()

    # Mobile chip set — four shorter examples in a single tight stack.
    # No st.columns: collapsing two columns on mobile leaves a wider gap
    # between rows than between sequential buttons in a single stack, so
    # the user sees an uneven 1-2 / 2-3 / 3-4 spacing pattern. Combining
    # the marker with the header in one st.markdown call also drops the
    # empty stMarkdown wrapper that was adding visible padding above
    # "Example questions:".
    with st.container():
        st.markdown(
            '<div data-ask-examples-mobile="true"></div>'
            '<div class="ask-examples-mobile-heading">'
            'Example questions:</div>',
            unsafe_allow_html=True,
        )
        for i, ex in enumerate(EXAMPLE_QUESTIONS_MOBILE):
            if st.button(ex, key=f"ask_ex_m_{i}", width="stretch"):
                st.session_state["_ask_pending_example"] = ex
                st.rerun()

    # Recorded research questions: one click replays the team's run.
    if replaying and recordings:
        with st.container():
            st.markdown("**Recorded research questions:**")
            rec_cols = st.columns(2)
            for i, rec in enumerate(sorted(recordings, key=lambda r: r["question"])):
                with rec_cols[i % 2]:
                    st.button(
                        rec["question"], key=f"ask_rec_{i}", width="stretch",
                        icon=":material/travel_explore:",
                        help=f"Recorded {str(rec.get('recorded') or '')[:10]} · "
                             f"cost then ${rec.get('cost_usd') or 0:.2f} · replay is free",
                        on_click=_ask_research, args=(rec["question"],),
                    )

    # ---- Input — st.chat_input gives us Enter-to-submit natively ----
    # Trade-off: chat_input is single-line (no Shift+Enter newline support).
    # Custom JS to map Enter onto a text_area + button is unreliable because
    # Streamlit's React-based button widget doesn't accept synthetic clicks
    # consistently — only real trusted user clicks trigger the WebSocket
    # message that runs the submit handler. chat_input bypasses this by
    # building its own submit pipeline that responds to Enter directly.
    _MIN_CHARS = 10
    submitted = st.chat_input(
        placeholder="Ask a question — e.g. \"How is Tesla performing this month?\"",
        max_chars=500,
        key="ask_chat_input",
    )

    # Layout for the secondary action buttons (Clear history, dev-only Clear cache).
    if _DEVELOPER_MODE:
        clear_history_col, clear_cache_col = st.columns([1, 1])
    else:
        clear_history_col = st.container()
        clear_cache_col = None

    with clear_history_col:
        # Marker pairs with mobile-only CSS to shrink the button to chip
        # size on small screens.
        st.markdown(
            '<div data-ask-clear-history="true"></div>',
            unsafe_allow_html=True,
        )
        if st.button("Clear history", width="stretch"):
            st.session_state.ask_history = []
            st.session_state.ask_last_ticker = None
            st.session_state.ask_recent_turns = []
            st.session_state.ask_research_session = None
            st.rerun()
    if clear_cache_col is not None:
        with clear_cache_col:
            stats = cache_stats()
            cached_total = stats["route"]["size"] + stats["ai_sql"]["size"]
            if st.button(
                f"Clear AI cache ({cached_total})",
                width="stretch",
                help=(
                    "Drop every cached LLM decision. The cache normally serves "
                    "repeat questions without an API call. Developer-only — "
                    "set STREAMLIT_CLIENT_TOOLBAR_MODE=developer to expose it."
                ),
            ):
                clear_ai_cache()
                st.rerun()

    # ---- Resolve pending input (chat_input or chip click) ----
    # We compute pending here but DEFER the actual query execution until
    # AFTER history rendering below. Reason: the optimistic "Thinking…"
    # card is rendered inline at the position of the _run_query call,
    # so it must come AFTER existing history to land at the bottom of
    # the conversation (chat-style) instead of floating above older
    # entries.
    pending = submitted or st.session_state.pop("_ask_pending_example", None)
    force_research = bool(st.session_state.pop("_ask_force_research", False))
    # Everyday questions on a local model cost nothing, so only questions
    # that may call Anthropic count toward the limits (research is counted
    # when it starts, below).
    count_everyday = not ai_client.local
    pending_trimmed: str | None = None
    if pending:
        candidate = pending.strip()
        if len(candidate) < _MIN_CHARS:
            st.warning(
                f"Please ask a longer question (at least {_MIN_CHARS} characters)."
            )
        elif count_everyday and (limit_msg := _check_limits()) is not None:
            st.warning(limit_msg)
        else:
            pending_trimmed = candidate

    # ---- Render history (chat-style: oldest first, newest at the bottom) ----
    if st.session_state.ask_history:
        st.markdown("---")
        shown = st.session_state.ask_history[-10:]
        for i, entry in enumerate(shown):
            _render_history_entry(
                entry, idx=i, db_url=db_url, latest=(i == len(shown) - 1),
            )
        # Anchor placed AFTER the newest entry so the scroll-to-bottom
        # snippet below can bring the freshly rendered answer flush with
        # the bottom of the visible content area (just above the pinned
        # chat input).
        st.markdown(
            '<div id="ask-history-bottom" style="scroll-margin-bottom: 0.5rem;"></div>',
            unsafe_allow_html=True,
        )

    # ---- Run pending query (deferred from above) ----
    # The thinking-card rendering happens here so it lands BELOW any
    # existing history entries — the visual position where the new
    # answer will appear after the rerun. Streamlit paints in document
    # order so the card is visible the instant the user submits, then
    # the AI roundtrip runs synchronously while the CSS dots animate.
    if pending_trimmed is not None:
        trimmed = pending_trimmed
        deep = research is not None and (
            force_research
            or st.session_state.get("ask_deep_research", False)
            or looks_like_why(trimmed)
        )
        thinking = st.empty()
        progress = render_thinking(
            thinking, trimmed,
            "Researching… (a team of agents, usually 1–3 minutes)" if deep else "Thinking…",
            research=deep,
        )

        # Pre-query scroll: bring the freshly rendered thinking card
        # into view BEFORE the AI roundtrip blocks the script. Without
        # this the user clicks submit, the page stays where it was, and
        # only the post-answer scroll repositions them — they miss the
        # "their question was received" feedback. Same rAF easing as
        # the post-answer scroll for a consistent feel.
        import streamlit.components.v1 as components
        components.html(
            """
            <script>
              (function () {
                const doc = window.parent.document;
                function easeInOutCubic(t) {
                  return t < 0.5
                    ? 4 * t * t * t
                    : 1 - Math.pow(-2 * t + 2, 3) / 2;
                }
                let tries = 0;
                const tick = setInterval(function () {
                  const container = doc.querySelector(
                    '[data-testid="stAppScrollToBottomContainer"]'
                  );
                  if (container) {
                    const start = container.scrollTop;
                    const target =
                      container.scrollHeight - container.clientHeight;
                    const delta = target - start;
                    if (Math.abs(delta) < 2) { clearInterval(tick); return; }
                    const t0 = performance.now();
                    function step(now) {
                      const t = Math.min(1, (now - t0) / 350);
                      container.scrollTop =
                        start + delta * easeInOutCubic(t);
                      if (t < 1) requestAnimationFrame(step);
                    }
                    requestAnimationFrame(step);
                    clearInterval(tick);
                  } else if (++tries > 20) {
                    clearInterval(tick);
                  }
                }, 50);
              })();
            </script>
            """,
            height=0,
        )

        outcome: dict | None = None
        if not deep:
            outcome = _run_query(
                trimmed, ai_client, db_url_readonly, db_url,
                last_ticker=st.session_state.ask_last_ticker,
                recent_turns=tuple(st.session_state.ask_recent_turns),
                session_id=st.session_state.get("_session_id"),
                research_mode=research is not None,
            )
            if outcome.get("kind") == "research":
                deep = True
                progress = render_thinking(
                    thinking, trimmed,
                    "Researching… (a team of agents, usually 1–3 minutes)",
                    research=True,
                )
            elif ai_client.local or research is not None:
                outcome["model_label"] = ai_client.label
        if deep:
            # A replay is free and calls nothing, so it skips the limits and
            # the question log, and never becomes a session to resume live.
            limit_msg = None if (count_everyday or replaying) else _check_limits()
            started = False
            if limit_msg is None and not replaying:
                limit_msg = _research_limits.start(
                    _visitor(client_ip_header),
                    daily_limit=research.daily_limit,
                    visitor_limit=research.visitor_limit,
                    max_concurrent=research.max_concurrent,
                )
                started = limit_msg is None
            if limit_msg is not None:
                outcome = {"ok": False, "kind": "limit", "msg": limit_msg}
            else:
                try:
                    result = run_with_progress(
                        trimmed, research, progress,
                        resume=None if replaying else st.session_state.ask_research_session,
                    )
                finally:
                    # Also when the visitor leaves mid-run and Streamlit stops
                    # the script: the run ends with it.
                    if started:
                        _research_limits.finish()
                if not replaying:
                    log_research(
                        db_url, trimmed, result, st.session_state.get("_session_id"),
                    )
                    if result.session_id:
                        st.session_state.ask_research_session = result.session_id
                outcome = outcome_for(result)
        thinking.empty()
        st.session_state.ask_history.append(
            {"question": trimmed, "outcome": outcome}
        )
        # Update the conversational anchor: only carry forward when the
        # query unambiguously narrowed to a single ticker. Multi-stock,
        # sector, and index queries clear it so a follow-up doesn't
        # silently pin to a stale stock.
        if outcome.get("via") == "research":
            syms = outcome["research"].symbols
            st.session_state.ask_last_ticker = syms[0] if len(syms) == 1 else None
        elif outcome.get("ok") and outcome.get("sql"):
            ticker = extract_single_ticker(outcome["sql"])
            st.session_state.ask_last_ticker = ticker

        # Update the multi-turn transcript window (used for referential
        # follow-ups beyond a single ticker). Only push successful turns
        # — failed/timeout ones aren't useful context. Cap at MAX_TURNS.
        if outcome.get("ok"):
            from src.ai.memory import (
                ConversationTurn, MAX_TURNS, extract_top_symbols,
            )
            r = outcome.get("result")
            top_symbols: tuple[str, ...] = ()
            if r is not None:
                top_symbols = extract_top_symbols(
                    list(r.columns), list(r.rows),
                )
            summary = (outcome.get("narrative") or "").strip()
            if outcome.get("via") == "research":
                top_symbols = tuple(outcome["research"].symbols[:10])
                summary = _first_sentences(outcome["research"].answer)
            turn = ConversationTurn(
                question=trimmed,
                top_symbols=top_symbols,
                summary=summary,
            )
            st.session_state.ask_recent_turns.append(turn)
            if len(st.session_state.ask_recent_turns) > MAX_TURNS:
                st.session_state.ask_recent_turns = (
                    st.session_state.ask_recent_turns[-MAX_TURNS:]
                )
        # Trigger scroll-to-newest on the next render so the user lands
        # on the answer they just asked for, instead of the page scroll
        # staying wherever it was when they hit Enter.
        st.session_state["_ask_scroll_pending"] = True
        st.rerun()

    # ---- One-shot scroll-to-newest after submission ----
    # Streamlit reruns from the top of the script and does not preserve or
    # adjust the page scroll position. Without this, the new answer lands at
    # the bottom of the history block but the viewport stays where it was —
    # often showing the example chips or an older entry. The components.html
    # iframe runs a small script in the parent document to bring the trailing
    # anchor into view, scrolling the page just far enough that the latest
    # Q/A sits above the bottom-pinned chat input.
    if st.session_state.get("_ask_scroll_pending") and st.session_state.ask_history:
        st.session_state["_ask_scroll_pending"] = False
        import streamlit.components.v1 as components

        components.html(
            """
            <script>
              (function () {
                const doc = window.parent.document;

                // Streamlit nests the page inside its own scroll container
                // (data-testid="stAppScrollToBottomContainer"). Native
                // scrollIntoView({behavior:'smooth'}) silently no-ops on
                // that container, and the document-level smooth-scroll API
                // doesn't reach into it either. So we drive scrollTop
                // ourselves via requestAnimationFrame with an easing curve.
                function easeInOutCubic(t) {
                  return t < 0.5
                    ? 4 * t * t * t
                    : 1 - Math.pow(-2 * t + 2, 3) / 2;
                }

                function smoothScrollTo(container, target, duration) {
                  const start = container.scrollTop;
                  const delta = target - start;
                  if (Math.abs(delta) < 2) return;
                  const t0 = performance.now();
                  function step(now) {
                    const t = Math.min(1, (now - t0) / duration);
                    container.scrollTop = start + delta * easeInOutCubic(t);
                    if (t < 1) requestAnimationFrame(step);
                  }
                  requestAnimationFrame(step);
                }

                // Retry briefly — the anchor div is rendered earlier in the
                // same rerun, but Streamlit mounts iframe children in a
                // separate pass so the parent DOM may not have settled yet.
                let tries = 0;
                const tick = setInterval(function () {
                  const anchor = doc.getElementById('ask-history-bottom');
                  const container = doc.querySelector(
                    '[data-testid="stAppScrollToBottomContainer"]'
                  );
                  if (anchor && container) {
                    // Position where anchor's bottom aligns with the
                    // container's bottom (matches block:'end'). The latest
                    // answer ends up just above the chat-input bar on both
                    // desktop and mobile.
                    const anchorRect = anchor.getBoundingClientRect();
                    const containerRect = container.getBoundingClientRect();
                    const anchorTopInContent =
                      anchorRect.top - containerRect.top + container.scrollTop;
                    const target =
                      anchorTopInContent + anchor.offsetHeight
                        - container.clientHeight;
                    const clamped = Math.max(
                      0,
                      Math.min(target, container.scrollHeight - container.clientHeight)
                    );
                    smoothScrollTo(container, clamped, 350);
                    clearInterval(tick);
                  } else if (++tries > 20) {
                    clearInterval(tick);
                  }
                }, 50);
              })();
            </script>
            """,
            height=0,
        )



def _first_sentences(text: str, limit: int = 240) -> str:
    """A short plain summary of a research answer for the conversation memory."""
    plain = " ".join(
        line.strip() for line in (text or "").splitlines()
        if line.strip() and not line.lstrip().startswith(("**Sources", "- [", "["))
    )
    plain = plain.replace("**", "").replace("_Not fact-checked._", "").strip()
    return plain if len(plain) <= limit else plain[: limit - 1].rsplit(" ", 1)[0] + "…"


def _render_history_entry(
    entry: dict, idx: int, db_url: str = "", latest: bool = False,
) -> None:
    """
    User-facing rendering. End users see only:
      - their question
      - the one-line answer, a chart when one helps, and the data table
        (folded away under the chart) — or a friendly error
      - row count and timing
      - on the newest answer: buttons that open its stocks in Stock Detail
        and suggested follow-up questions

    Developer mode (STREAMLIT_CLIENT_TOOLBAR_MODE=developer) additionally
    surfaces: routing path, template name, SQL, bound params, token usage.
    Implementation details (queries, SQL, "AI-SQL", template names) are not
    exposed to end users.
    """
    if entry["outcome"].get("via") == "research":
        render_research_entry(
            entry, idx, db_url=db_url, latest=latest, open_stock=_open_in_stock_detail,
        )
        return
    with st.container(border=True):
        st.markdown(f"**Q:** {entry['question']}")
        outcome = entry["outcome"]

        if outcome["ok"]:
            r = outcome["result"]
            cached = outcome.get("from_cache", False)

            # Dev-only: which path served this query
            if _DEVELOPER_MODE:
                via = outcome.get("via", "ai_sql")
                badge = (
                    f"via template · `{outcome['template_name']}`"
                    if via == "template"
                    else "via AI-SQL"
                )
                if cached:
                    badge += " · cached (no API call)"
                st.caption(badge)
            elif cached:
                # End users still get a small "instant" hint when no API was hit
                st.caption("instant response (no AI call)")

            narrative = outcome.get("narrative")
            if narrative:
                st.markdown(f"**A:** {narrative}")

            df = pd.DataFrame(r.rows, columns=r.columns)
            hint = None
            if outcome.get("via") == "template":
                tmpl = TEMPLATES.get(outcome.get("template_name") or "")
                hint = tmpl.chart if tmpl else None
            try:
                fig = build_answer_chart(df, hint)
            except Exception:
                fig = None   # a chart is a nicety; the table always renders
            if fig is not None:
                st.plotly_chart(
                    fig, width="stretch", key=f"ask_chart_{idx}",
                    config={"displayModeBar": False},
                )
                with st.expander(f"Data ({r.row_count} rows)"):
                    st.dataframe(df, width="stretch", hide_index=True)
            else:
                st.dataframe(df, width="stretch", hide_index=True)

            meta_parts = [f"{r.row_count} rows", f"{r.duration_ms} ms"]
            if r.truncated:
                meta_parts.append("truncated to 1000")
            if outcome.get("model_label"):
                meta_parts.append(outcome["model_label"])
            if _DEVELOPER_MODE:
                tokens = outcome.get("tokens") or {}
                if tokens.get("cache_read", 0) > 0:
                    meta_parts.append(f"cached {tokens['cache_read']} tok")
            st.caption(" · ".join(meta_parts))

            if latest:
                _render_next_steps(outcome, df, idx, db_url)

            # Dev-only: technical details (SQL + bound params)
            if _DEVELOPER_MODE:
                via = outcome.get("via", "ai_sql")
                label = (
                    "Show template SQL + bound params"
                    if via == "template"
                    else "Show generated SQL"
                )
                with st.expander(label):
                    st.code(outcome["sql"], language="sql")
                    if via == "template" and outcome.get("template_params"):
                        st.markdown("**Bound parameters:**")
                        st.json(outcome["template_params"])
        else:
            kind = outcome["kind"]
            if kind == "cannot_answer":
                st.info(
                    f"AI couldn't answer this from the available data. "
                    f"{outcome['msg']}"
                )
                if outcome.get("can_research") and latest:
                    st.button(
                        "Ask the research team instead",
                        key=f"ask_research_{idx}", icon=":material/travel_explore:",
                        on_click=_ask_research, args=(entry["question"],),
                    )
            elif kind == "limit":
                st.warning(outcome["msg"])
            elif kind == "unsafe":
                st.error(
                    "Could not generate a safe AI response. Please rephrase "
                    "your question."
                )
                if _DEVELOPER_MODE and outcome.get("sql"):
                    with st.expander("Show generated SQL (rejected)"):
                        st.code(outcome["sql"], language="sql")
                    st.caption(f"Detail: {outcome['msg']}")
            elif kind == "timeout":
                st.warning(
                    "AI response took too long and was cancelled. "
                    "Try narrowing the date range or filtering by sector."
                )
                if _DEVELOPER_MODE and outcome.get("sql"):
                    with st.expander("Show generated SQL"):
                        st.code(outcome["sql"], language="sql")
            elif kind == "execution":
                st.error("Could not retrieve data for this question.")
                if _DEVELOPER_MODE:
                    if outcome.get("sql"):
                        with st.expander("Show generated SQL"):
                            st.code(outcome["sql"], language="sql")
                    st.caption(f"Detail: {outcome['msg']}")
            elif kind in ("generation", "ai_error"):
                if "Ollama" in (outcome.get("msg") or ""):  # local server down or not started
                    st.error(outcome["msg"].removeprefix("router: "))
                    return
                st.error(
                    "Could not generate an AI response. "
                    "Please try rephrasing your question."
                )
                if _DEVELOPER_MODE:
                    st.caption(f"Detail: {outcome['msg']}")
            else:
                st.error("Something went wrong. Please try again.")
                if _DEVELOPER_MODE:
                    st.caption(f"Detail: {outcome['msg']}")


def _render_next_steps(outcome: dict, df: pd.DataFrame, idx: int, db_url: str) -> None:
    """Stock Detail links for the answer's stocks, then follow-up questions."""
    from src.ai.memory import extract_top_symbols

    symbols = extract_top_symbols(list(df.columns), df.values.tolist(), max_n=5)
    if symbols and db_url:
        with st.container(
            horizontal=True, key=f"ask_open_{idx}", gap="small",
            vertical_alignment="center",
        ):
            st.caption("Open in Stock Detail:", width="content")
            for sym in symbols:
                st.button(
                    f"{sym} ↗", key=f"ask_open_{idx}_{sym}", type="tertiary",
                    on_click=_open_in_stock_detail, args=(sym, db_url),
                )
    followups = outcome.get("followups") or []
    if followups:
        with st.container(horizontal=True, key=f"ask_next_{idx}", gap="small"):
            for j, q in enumerate(followups):
                st.button(
                    q, key=f"ask_next_{idx}_{j}", icon=":material/arrow_forward:",
                    on_click=_ask_followup, args=(q,),
                )

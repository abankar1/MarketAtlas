"""
Research mode in the Ask AI tab (local only).

With research_agents on, questions about why something moved go to the
research team in src/research: a lead Claude agent with the market-data
tools and three specialists. This module decides when a question needs it,
runs it with live progress in the thinking card, logs it to nl_queries
(path='research'), and draws the answer with its data and research trail.
"""
from __future__ import annotations

import html
import json
import re
import time
from typing import Any, Callable

import pandas as pd
import streamlit as st

from src.dashboard.ask_charts import build_answer_chart
from src.dashboard.news import render_article_card
from src.db.repositories import log_nl_query

_WHY = re.compile(
    r"\bwhy\b"
    r"|\bwhat\s+(?:caused|drove|made|is\s+driving|was\s+driving|happened\s+(?:to|with))\b"
    r"|\breasons?\s+(?:for|behind)\b"
    r"|\bbehind\s+(?:the|this|that)\s+(?:move|drop|rally|sell-?off|jump|fall|decline|surge|slide)\b",
    re.IGNORECASE,
)
_MAX_PROGRESS_LINES = 9
_MAX_CHARTS = 3

_STYLE = """
<style>
.ask-progress { margin-top: 0.4rem; font-size: 0.82rem; line-height: 1.45;
  color: rgba(49, 51, 63, 0.75); }
.ask-progress .t { font-variant-numeric: tabular-nums; color: rgba(49, 51, 63, 0.5);
  margin-right: 0.35rem; }
.ask-progress .who { font-weight: 600; margin-right: 0.3rem; }
.ask-progress-counts { margin-top: 0.3rem; font-size: 0.78rem;
  color: rgba(49, 51, 63, 0.55); }
</style>
"""


def looks_like_why(question: str) -> bool:
    """A question that asks for reasons skips the router and goes to research."""
    return bool(_WHY.search(question or ""))


def _clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


def render_thinking(slot, question: str, label: str, research: bool):
    """
    Draw the thinking card into `slot` (an st.empty). Returns a placeholder
    for progress lines when `research` is True, else None.
    """
    with slot.container():
        with st.container(border=True):
            st.markdown(f"**Q:** {question}")
            st.markdown(
                '<div class="ask-thinking">'
                '<div class="ask-thinking-dot"></div>'
                '<div class="ask-thinking-dot"></div>'
                '<div class="ask-thinking-dot"></div>'
                f'<span class="ask-thinking-text">{html.escape(label)}</span>'
                "</div>",
                unsafe_allow_html=True,
            )
            return st.empty() if research else None


def run_with_progress(question: str, cfg, progress, *, resume: str | None = None):
    """Run one research question, streaming its progress into `progress`."""
    from src.research.orchestrator import run_research_sync

    st.markdown(_STYLE, unsafe_allow_html=True)
    t0 = time.monotonic()
    lines: list[str] = []
    counts = {"agent_start": 0, "search": 0, "fetch": 0}

    def on_event(ev) -> None:
        if ev.kind in counts:
            counts[ev.kind] += 1
        who = "" if ev.agent == "lead" else f'<span class="who">{html.escape(ev.agent)}</span>'
        lines.append(
            f'<div><span class="t">{_clock(time.monotonic() - t0)}</span>'
            f"{who}{html.escape(ev.text)}</div>"
        )
        tally = (
            f"{counts['agent_start']} agent run{'s' if counts['agent_start'] != 1 else ''} · "
            f"{counts['search']} searches · {counts['fetch']} pages read"
        )
        progress.markdown(
            '<div class="ask-progress">' + "".join(lines[-_MAX_PROGRESS_LINES:]) + "</div>"
            f'<div class="ask-progress-counts">{tally}</div>',
            unsafe_allow_html=True,
        )

    result = run_research_sync(question, cfg, on_event=on_event, resume=resume)
    if result.status == "error" and resume:
        # The saved conversation may be gone (cache cleared): start fresh.
        lines.clear()
        result = run_research_sync(question, cfg, on_event=on_event)
    return result


def log_research(db_url: str, question: str, result, session_id: str | None) -> None:
    """One nl_queries row per research question: tokens, cost and the full trail."""
    status = {
        "success": "success", "budget": "budget_exceeded", "max_turns": "max_turns",
    }.get(result.status, "ai_error")
    tok = result.tokens()
    log_nl_query(
        db_url,
        question=question,
        status=status,
        error_message=result.error,
        duration_ms=result.duration_ms,
        input_tokens=tok["input"],
        output_tokens=tok["output"],
        cache_read_tokens=tok["cache_read"],
        cache_creation_tokens=tok["cache_creation"],
        path="research",
        template_params={
            "cost_usd": round(result.cost_usd, 4),
            "agents": 1 + result.agent_runs,
            "lead_model": result.model,
            "fact_checked": result.fact_checked,
            "searches": len(result.searches),
            "pages": len(result.pages),
        },
        raw_response=json.dumps(result.trail(), default=str),
        session_id=session_id,
    )


def outcome_for(result) -> dict:
    """History entry outcome for a research run."""
    ok = result.status in ("success", "budget", "max_turns") and bool(result.answer)
    return {"ok": ok, "via": "research", "research": result,
            "kind": None if ok else "research_error", "msg": result.error or ""}


def summary_line(r) -> str:
    """'Research team · lead claude-sonnet-5-5 · 4 agents · fact-checked · …'"""
    secs = r.duration_ms // 1000
    parts = [
        "Research team",
        f"lead {r.model}",
        f"{1 + r.agent_runs} agents",
        "fact-checked" if r.fact_checked else "not fact-checked",
        f"{len(r.searches)} searches",
        f"{len(r.pages)} pages read",
        f"${r.cost_usd:.2f}",
        f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s",
    ]
    if getattr(r, "replayed_from", None):
        parts.append(f"replay of the {str(r.replayed_from)[:10]} run")
    return " · ".join(parts)


_URL = re.compile(r"https?://\S+")
_SOURCES = re.compile(r"^\s*(\*\*Sources\*\*:?)\s*(.*)$")


def _list_sources(answer: str) -> str:
    """Bare URLs become one list item each. Markdown otherwise runs the lines
    of the Sources block (or several URLs on one line) into one paragraph."""
    out: list[str] = []
    for line in answer.splitlines():
        head = _SOURCES.match(line)
        rest = head.group(2) if head else line
        bare = rest.strip().lstrip("-* ").strip()
        urls = _URL.findall(bare)
        only_urls = bool(urls) and not _URL.sub("", bare).strip()
        if head:
            out += [head.group(1), ""]
            if not only_urls and rest.strip():
                out.append(rest)
        if only_urls:
            out += [f"- {u}" for u in urls]
        elif not head:
            out.append(line)
    return "\n".join(out)


def _md(text: str) -> str:
    """Streamlit markdown reads $...$ as math; prices need a literal $."""
    return text.replace("$", "\\$")


def _moves_frames(r) -> list[tuple[str, pd.DataFrame]]:
    """One price frame per symbol: the widest range the team looked at."""
    best: dict[str, Any] = {}
    for rec in r.records:
        if rec.kind != "moves" or not rec.data:
            continue
        sym = rec.args.get("symbol")
        if sym not in best or len(rec.data) > len(best[sym].data):
            best[sym] = rec
    frames = []
    for sym, rec in best.items():
        df = pd.DataFrame(rec.data)[["date", "close", "change_pct"]].sort_values("date")
        frames.append((f"{sym} close, {rec.args['start']} to {rec.args['end']}", df))
    return frames[:_MAX_CHARTS]


def _day_rows(r) -> pd.DataFrame | None:
    rows, seen = [], set()
    for rec in r.records:
        if rec.kind != "context" or not rec.data or not rec.data.get("stock"):
            continue
        s, f = rec.data["stock"], rec.data["facts"]
        key = (s["symbol"], f["trading_day"])
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "day": f["trading_day"],
            "symbol": s["symbol"],
            "move %": round(s["return_pct"], 2),
            "volume vs 20d": round(s["volume_vs_20d"], 1) if s["volume_vs_20d"] else None,
            "sector": s["sector"],
            "sector avg %": round(s["sector_avg_pct"], 2) if s["sector_avg_pct"] is not None else None,
            "market avg %": round(s["market_avg_pct"], 2),
            "rank in sector": (
                f"{s['sector_rank']} {s['rank_side']} of {s['sector_stocks']}"
                if s["sector_rank"] else ""
            ),
        })
    return pd.DataFrame(rows) if rows else None


def _render_data(r, idx: int) -> None:
    frames = _moves_frames(r)
    day_rows = _day_rows(r)
    heads = [rec for rec in r.records if rec.kind == "headlines" and rec.data and rec.data["articles"]]
    queries = [rec for rec in r.records if rec.kind == "query" and rec.data and rec.data["rows"]]
    if not (frames or day_rows is not None or heads or queries):
        return
    with st.expander("Numbers and headlines the team used", expanded=False):
        for j, (title, df) in enumerate(frames):
            fig = build_answer_chart(df[["date", "close"]])
            if fig is not None:
                fig.update_layout(height=230, title=dict(text=title, font=dict(size=13)))
                st.plotly_chart(fig, width="stretch", key=f"ask_rs_chart_{idx}_{j}",
                                config={"displayModeBar": False})
        if day_rows is not None:
            st.caption("The stock's day against its sector and the market (equal-weighted averages of member stocks).")
            st.dataframe(day_rows, width="stretch", hide_index=True)
        for rec in heads:
            st.caption(rec.title)
            for a in rec.data["articles"]:
                render_article_card(a)
        for rec in queries:
            st.caption(rec.title)
            st.dataframe(
                pd.DataFrame(rec.data["rows"], columns=rec.data["columns"]),
                width="stretch", hide_index=True,
            )


def _render_trail(r) -> None:
    with st.expander("Research trail", expanded=False):
        tok = r.tokens()
        st.caption(_md(
            f"Lead {r.model} · {r.num_turns} lead turns · "
            f"{tok['input'] + tok['cache_read'] + tok['cache_creation']:,} input tokens "
            f"({tok['cache_read']:,} cached) · {tok['output']:,} output · ${r.cost_usd:.3f}"
            + (f" · {r.agent_denied} extra agent run refused by the cap" if r.agent_denied else "")
        ))
        agents_tab, search_tab, pages_tab, calls_tab = st.tabs(
            [f"Agents ({len(r.agents)})", f"Searches ({len(r.searches)})",
             f"Pages ({len(r.pages)})", f"Data calls ({len(r.records)})"]
        )
        with agents_tab:
            if not r.agents:
                st.caption("The lead answered without sending anyone.")
            for a in r.agents:
                st.markdown(f"**{a['type']}** · {_md(a['description'])} · _{a['status']}_")
                if a.get("report"):
                    with st.container(height=180, border=True):
                        st.markdown(_md(a["report"]))
        with search_tab:
            for s in r.searches:
                st.markdown(f"- {html.escape(s['agent'])}: {_md(s['query'])}")
        with pages_tab:
            for p in r.pages:
                url = p["url"]
                st.markdown(f"- {html.escape(p['agent'])}: [{_md(url[:90])}]({url})")
        with calls_tab:
            for rec in r.records:
                mark = " ⚠️ " + _md(rec.title) if rec.kind == "error" else ""
                st.markdown(f"- `{rec.tool}` {_md(json.dumps(rec.args, default=str))}{mark}")


def render_research_entry(
    entry: dict, idx: int, *, db_url: str, latest: bool,
    open_stock: Callable[[str, str], None],
) -> None:
    r = entry["outcome"]["research"]
    with st.container(border=True):
        st.markdown(f"**Q:** {entry['question']}")
        st.caption(_md(summary_line(r)))
        if r.status == "budget":
            st.warning(
                "Stopped at the spend cap for one question "
                "(`research_budget_usd`). This is what the team had so far."
            )
        elif r.status == "max_turns":
            st.warning("Stopped at the turn limit. This is what the team had so far.")
        if r.answer:
            st.markdown(_md(_list_sources(r.answer)))
        elif r.status == "error":
            st.error(f"The research run failed. {r.error or ''}".strip())
        _render_data(r, idx)
        _render_trail(r)
        if latest and db_url and r.symbols:
            with st.container(
                horizontal=True, key=f"ask_rs_open_{idx}", gap="small",
                vertical_alignment="center",
            ):
                st.caption("Open in Stock Detail:", width="content")
                for sym in r.symbols[:5]:
                    st.button(
                        f"{sym} ↗", key=f"ask_rs_open_{idx}_{sym}", type="tertiary",
                        on_click=open_stock, args=(sym, db_url),
                    )

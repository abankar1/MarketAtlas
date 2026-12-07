"""
One-line conversational summary of a SQL result.

After the SQL runs and we have rows, we send (question, columns, rows) to
a short Haiku call and ask for a 1-2 sentence answer in stock context. The
SQL-generation LLM stays focused on SQL; this layer turns numbers into the
kind of reply a human would write.

The same call also suggests 2-3 short follow-up questions, shown as
buttons under the answer.

Cached on (question, columns, rows-hash) — re-asking the same question
against the same underlying data costs nothing.
"""
from __future__ import annotations

import hashlib
import json
import re

from .cache import TTLCache, PROMPT_VERSION
from .client import AIClient, AIClientError


_NARRATE_CACHE = TTLCache()


SYSTEM_PROMPT = """\
You are a financial-data narrator for a stock-market dashboard.

Given (1) the user's original question and (2) rows returned by a SQL query,
write a SHORT one-liner that directly answers what the user asked.

Style:
- 1-2 sentences, ~30 words max (excluding any optional tab pointer below).
- Use the actual numbers from the rows (price as $X.XX, % with one decimal
  like +12.6%, volume in M/B).
- Match the tone of the question. "Looks like X is dying" → respond
  directly ("Actually holding up — TSLA up 4.2% over 30d on 92M avg vol")
  rather than a neutral readout.
- Refer to stocks by ticker symbol.
- Never invent data not in the rows. Never speculate beyond the numbers.
- No disclaimers, no "not financial advice", no addressing the user.
- For aggregate / multi-row results, give the headline finding (top mover,
  count, range) instead of listing rows.

OPTIONAL TAB POINTER:
The Market Atlas web app has these other tabs:
  • Heatmap — full-market treemap with daily moves, top/bottom 5 banner.
  • Sector Synopsis — every GICS sector's gainers, losers, breadth.
  • Stock Detail — full OHLCV history + chart for a single ticker.
  • News — recent headlines + sentiment for a ticker.

If — and only if — one of those tabs would show MEANINGFULLY MORE than
the answer already gives, append ONE short sentence pointing the user
there. Use the format: " See the **Stock Detail** tab for the full chart."
— always include the literal word "tab" after the bold name, so the user
knows it's a tab in this app. One tab name in **bold**, one trailing
sentence. Never recommend "Ask AI" itself. Never append more than one
pointer. Skip the pointer entirely if the answer is already complete
(e.g. a single-aggregate question whose exact answer is in the row).

FOLLOW-UP QUESTIONS:
After the answer, suggest 2-3 natural next questions the user might ask.
- Each under 60 characters, phrased the way a user would type it.
- Build on THIS result: name the tickers or sectors it surfaced.
- Only questions answerable from daily price, volume, GICS sector and
  index membership (S&P 500, NASDAQ-100, Dow 30) data: returns, rankings,
  52-week highs/lows, volume spikes, sector performance, price history.
  Never news, reasons, fundamentals, forecasts or advice: no "why"
  questions, and no comparisons with an index level (only member stocks
  are stored, not the S&P 500 / NASDAQ-100 / Dow index values).
- Don't repeat the question already asked.

OUTPUT FORMAT (exactly):
<answer>the one-liner, plus the optional tab pointer</answer>
<followups>
first question
second question
</followups>
No other text, no markdown headers, no quotes.
"""


_ANSWER_RE = re.compile(r"<answer>(.*?)</answer>", re.DOTALL | re.IGNORECASE)
_FOLLOWUPS_RE = re.compile(r"<followups>(.*?)(?:</followups>|$)", re.DOTALL | re.IGNORECASE)
_MAX_FOLLOWUPS = 3
# Follow-ups the data can't answer, whatever the prompt says.
_UNANSWERABLE = re.compile(
    r"^\s*why\b|\breason|\bnews\b|\bforecast|\bpredict|\bshould i\b|\bbuy\b|\bsell\b"
    r"|\bdr[oi]ve\b|\bdriv(?:er|ing)|\bcaus|\bbehind\b|\bexplain|\bevent|\btied to\b",
    re.IGNORECASE,
)


# Research mode (local only) answers "why" questions, so only advice and
# forecasts stay out of the follow-ups there.
_ADVICE = re.compile(
    r"\bforecast|\bpredict|\bshould i\b|\bbuy\b|\bsell\b", re.IGNORECASE,
)

# Added to the USER message in research mode; the system prompt is unchanged.
RESEARCH_FOLLOWUP_HINT = """\
<research_mode>
A research team can now answer "why" questions with web sources, so the rule
against "why" follow-ups does not apply here: make the first follow-up a short
"why" question about the most notable move in this result, naming the ticker
or sector and when (e.g. "Why did NVDA fall 7.8% on Dec 4?"). The other
follow-ups follow the usual rules.
</research_mode>
"""


def parse_response(
    text: str, *, allow_why: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """
    Split the model output into (answer, follow-up questions). Tolerates a
    missing <answer> tag (whole text is the answer) and a truncated
    <followups> block. Follow-ups are de-duplicated and capped at 3.
    allow_why (research mode) keeps "why" follow-ups; advice is always dropped.
    """
    blocked = _ADVICE if allow_why else _UNANSWERABLE
    text = (text or "").strip()
    m = _ANSWER_RE.search(text)
    if m:
        answer = m.group(1).strip()
    else:
        answer = _FOLLOWUPS_RE.sub("", text).strip()
    answer = re.sub(r'^[\'"]\s*|\s*[\'"]$', "", answer).strip()

    followups: list[str] = []
    fm = _FOLLOWUPS_RE.search(text)
    if fm:
        for line in fm.group(1).splitlines():
            q = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip().strip('"')
            if (
                8 <= len(q) <= 90
                and not blocked.search(q)
                and q.lower() not in {f.lower() for f in followups}
            ):
                followups.append(q)
            if len(followups) >= _MAX_FOLLOWUPS:
                break
    return answer, tuple(followups)


def _coerce(v):
    """psycopg Decimal/date/datetime → JSON-friendly types."""
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if hasattr(v, "__float__") and not isinstance(v, bool):
        return float(v)
    return v


def _series_summary(cols: list[str], rows: list[tuple]) -> dict | None:
    """
    For a long time series (a date column, optionally one series per
    symbol), per-series first / last / high / low of each numeric column,
    so the narrator sees the whole path rather than its first and last rows.
    """
    date_i = next(
        (i for i, c in enumerate(cols)
         if c.lower() in ("date", "day", "trade_date", "week", "month")),
        None,
    )
    if date_i is None:
        return None
    sym_i = next((i for i, c in enumerate(cols) if c.lower() == "symbol"), None)
    num_i = [
        i for i, c in enumerate(cols)
        if i not in (date_i, sym_i) and rows and _is_num(rows[0][i])
    ]
    groups: dict[str, list[tuple]] = {}
    for r in rows:
        groups.setdefault(str(r[sym_i]) if sym_i is not None else "all", []).append(r)
    out = {}
    for key, g in groups.items():
        g = sorted(g, key=lambda r: r[date_i])
        stats = {"from": _coerce(g[0][date_i]), "to": _coerce(g[-1][date_i]), "points": len(g)}
        for i in num_i:
            vals = [(r[i], r[date_i]) for r in g if r[i] is not None]
            if not vals:
                continue
            hi = max(vals, key=lambda v: v[0])
            lo = min(vals, key=lambda v: v[0])
            stats[cols[i]] = {
                "first": _coerce(vals[0][0]), "last": _coerce(vals[-1][0]),
                "high": _coerce(hi[0]), "high_date": _coerce(hi[1]),
                "low": _coerce(lo[0]), "low_date": _coerce(lo[1]),
            }
        out[key] = stats
    return out


def _is_num(v) -> bool:
    return not isinstance(v, bool) and hasattr(v, "__float__") and not hasattr(v, "isoformat")


def _serialise(columns: list[str], rows: list[tuple]) -> str:
    """Pack rows into compact JSON. Cap large results to keep prompt small."""
    cols = list(columns)
    total = len(rows)
    if total > 25 and (summary := _series_summary(cols, list(rows))) is not None:
        return json.dumps(
            {"columns": cols, "row_count": total, "series_summary": summary},
            default=str,
        )
    if total > 25:
        sample = list(rows[:20]) + list(rows[-5:])
        payload = {
            "columns": cols,
            "row_count": total,
            "rows_shown": len(sample),
            "rows": [{c: _coerce(v) for c, v in zip(cols, r)} for r in sample],
        }
    else:
        payload = {
            "columns": cols,
            "row_count": total,
            "rows": [{c: _coerce(v) for c, v in zip(cols, r)} for r in rows],
        }
    return json.dumps(payload, default=str)


def _key(
    question: str,
    columns: list[str],
    rows: list[tuple],
    *,
    last_ticker: str | None = None,
    transcript_hash: str = "",
    research: bool = False,
) -> str:
    h = hashlib.sha1()
    # PROMPT_VERSION invalidates stale cached narratives whenever the
    # narrate system prompt changes (e.g. tab list or formatting rules).
    h.update(PROMPT_VERSION.encode())
    h.update(b"|")
    h.update(question.strip().lower().encode())
    h.update(b"|")
    h.update((last_ticker or "").upper().encode())
    h.update(b"|")
    h.update(transcript_hash.encode())
    h.update(b"|")
    h.update(",".join(columns).encode())
    h.update(b"|")
    # Order matters for "top N" results, so don't sort. Cap to avoid hashing
    # gigantic tables — first 50 rows are enough to discriminate.
    for row in rows[:50]:
        h.update(repr(row).encode())
    if research:
        h.update(b"|research")
    return h.hexdigest()


def summarize(
    client: AIClient,
    question: str,
    columns: list,
    rows: list,
    *,
    last_ticker: str | None = None,
    recent_turns: tuple | list | None = None,
    research: bool = False,
) -> tuple[str, dict, tuple[str, ...]] | None:
    """
    Return (narrative, token_usage_dict, follow_up_questions) or None on
    failure.

    `last_ticker` is the conversational anchor from the prior query — when
    present, the narrator can resolve referential pronouns ("it", "that
    stock") even if the SQL result columns don't include the symbol.

    `recent_turns` carries the multi-turn transcript so the narrator can
    write follow-ups that reference earlier results coherently
    ("Of those 22 stocks, 8 are gainers...").

    Never raises — narration is best-effort. The dataframe still renders
    if this call fails, and the user just doesn't get the one-liner.
    """
    from src.ai.memory import format_transcript, transcript_hash as _hash_turns

    cols = list(columns)
    row_list = list(rows)

    if not row_list:
        return ("No rows matched.", {"input": 0, "output": 0, "cached": True}, ())

    t_hash = _hash_turns(recent_turns)
    key = _key(
        question, cols, row_list,
        last_ticker=last_ticker, transcript_hash=t_hash, research=research,
    )
    cached = _NARRATE_CACHE.get(key)
    if cached is not None:
        text, followups = cached
        return (text, {"input": 0, "output": 0, "cached": True}, followups)

    transcript = format_transcript(recent_turns)
    context_line = (
        f"Previously discussed ticker: {last_ticker}\n"
        if last_ticker else ""
    )
    user_payload = (
        (RESEARCH_FOLLOWUP_HINT + "\n" if research else "")
        + (transcript + "\n" if transcript else "")
        + f"{context_line}Question: {question}\n\n"
        + f"Result data:\n{_serialise(cols, row_list)}"
    )

    try:
        resp = client.complete(
            system=SYSTEM_PROMPT,
            user=user_payload,
            max_tokens=260,
            temperature=0.2,
            cacheable_system=True,
        )
    except AIClientError:
        return None

    text, followups = parse_response(resp.text, allow_why=research)
    if not text:
        return None

    _NARRATE_CACHE.set(key, (text, followups))
    return (text, {
        "input": resp.input_tokens,
        "output": resp.output_tokens,
        "cached": False,
    }, followups)


def clear_cache() -> None:
    _NARRATE_CACHE.clear()


def cache_stats() -> dict:
    return _NARRATE_CACHE.stats()

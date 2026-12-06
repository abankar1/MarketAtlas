"""Research mode in the AI layer: router hint, route cache mode, why follow-ups,
as-of-day recap facts, and the "why" detector. Public behaviour must not change."""
import datetime as dt

import pytest

from src.ai import cache as cache_mod
from src.ai import intent_router as ir
from src.ai import narrate
from src.ai import recap
from src.ai.client import AIResponse
from src.dashboard.ask_research import looks_like_why


class FakeClient:
    model = "fake"

    def __init__(self, text):
        self.text = text
        self.calls = []

    def complete(self, **kw):
        self.calls.append(kw)
        return AIResponse(self.text, 1, 1, 0, 0, "stop_sequence", "fake")


# ---- router -------------------------------------------------------------------

def test_research_answer_needs_research_mode():
    raw = '<json>{"template": null, "research": true}</json>'
    assert isinstance(ir.parse_routing_response(raw), ir.RoutingMiss)
    assert isinstance(ir.parse_routing_response(raw, allow_research=True), ir.RoutingResearch)


def test_route_hint_goes_in_user_message_only():
    c = FakeClient('<json>{"template": null, "research": true}')
    out = ir.route(c, "Why did NVDA fall on Friday?", research=True)
    assert isinstance(out, ir.RoutingResearch)
    sent = c.calls[-1]
    assert sent["system"] == ir.SYSTEM_PROMPT                   # cached prefix unchanged
    assert sent["user"].startswith(ir.RESEARCH_HINT)

    c2 = FakeClient('<json>{"template": null}')
    ir.route(c2, "Why did NVDA fall on Friday?")
    assert "research_mode" not in c2.calls[-1]["user"]


# ---- route cache -------------------------------------------------------------------

def test_default_cache_key_is_unchanged():
    key = cache_mod._key("Top movers?", "m", "NVDA", transcript_hash="h")
    assert key == f"{cache_mod.PROMPT_VERSION}::m::NVDA::h::top movers?"
    assert cache_mod._key("Top movers?", "m", "NVDA", transcript_hash="h", mode="research") == "research::" + key


def test_research_decisions_cache_separately():
    cache_mod.clear_all()
    q = "What was behind the drop in chip stocks?"
    cache_mod.store_route_research(q, "m")
    assert cache_mod.lookup_route(q, "m", mode="research").kind == "research"
    assert cache_mod.lookup_route(q, "m") is None              # public mode never sees it
    cache_mod.store_route_miss(q, "m")
    assert cache_mod.lookup_route(q, "m").kind == "miss"
    assert cache_mod.lookup_route(q, "m", mode="research").kind == "research"
    cache_mod.clear_all()


# ---- narrate --------------------------------------------------------------------------

FOLLOWUPS = """<answer>NVDA fell 7.8% on Dec 4.</answer>
<followups>
Why did NVDA fall 7.8% on Dec 4?
Should I buy NVDA now?
How did AMD do this week?
</followups>"""


def test_why_followups_only_in_research_mode():
    _, public = narrate.parse_response(FOLLOWUPS)
    assert public == ("How did AMD do this week?",)
    _, research = narrate.parse_response(FOLLOWUPS, allow_why=True)
    assert research == ("Why did NVDA fall 7.8% on Dec 4?", "How did AMD do this week?")


def test_narrate_hint_and_cache_key():
    narrate.clear_cache()
    c = FakeClient(FOLLOWUPS)
    out = narrate.summarize(c, "How did NVDA do?", ["symbol", "pct"], [("NVDA", -7.8)], research=True)
    assert out[2][0].startswith("Why did NVDA")
    assert c.calls[-1]["user"].startswith(narrate.RESEARCH_FOLLOWUP_HINT)
    assert c.calls[-1]["system"] == narrate.SYSTEM_PROMPT
    # The public answer for the same rows is a separate cache entry.
    narrate.summarize(c, "How did NVDA do?", ["symbol", "pct"], [("NVDA", -7.8)])
    assert len(c.calls) == 2
    assert "research_mode" not in c.calls[-1]["user"]
    narrate.clear_cache()


# ---- recap facts as of a day ---------------------------------------------------------------

def test_daily_recap_query_unchanged_and_as_of_variant():
    assert "ts >= NOW() - INTERVAL '45 days'" in recap._FACTS_SQL
    assert "%(" not in recap._FACTS_SQL
    assert "ts >= %(day_end)s - INTERVAL '45 days' AND ts < %(day_end)s" in recap.FACTS_AS_OF_SQL
    assert recap._FACTS_SQL.replace(
        "ts >= NOW() - INTERVAL '45 days'",
        "ts >= %(day_end)s - INTERVAL '45 days' AND ts < %(day_end)s",
    ) == recap.FACTS_AS_OF_SQL
    assert recap.as_of_params(dt.date(2026, 12, 31)) == {
        "day_end": dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
    }


# ---- why detector ---------------------------------------------------------------------------

@pytest.mark.parametrize("q", [
    "Why did NVDA fall last week?",
    "what drove the tech selloff",
    "What caused Oracle's drop on Friday?",
    "Reasons behind AAPL's jump",
    "What's behind the selloff in chips? Anything behind the drop?",
    "What happened to CRWV yesterday?",
])
def test_looks_like_why(q):
    assert looks_like_why(q)


@pytest.mark.parametrize("q", [
    "Top 10 NASDAQ-100 decliners this week",
    "How far is NVDA below its 52-week high?",
    "Which sectors are holding up best?",
    "Show me who's behind on returns",  # no reason being asked for
])
def test_not_why(q):
    assert not looks_like_why(q)


def test_answer_sources_render_one_per_line():
    from src.dashboard.ask_research import _list_sources
    a = "**Why**: x [A](https://a.com)\n\n**Sources** https://a.com/1\nhttps://b.com/2 https://c.com/3"
    assert _list_sources(a).endswith("**Sources**\n\n- https://a.com/1\n- https://b.com/2\n- https://c.com/3")
    # Linked sources and URLs inside prose are left alone.
    assert "[A](https://a.com), [B](https://b.com)" in _list_sources("**Sources**: [A](https://a.com), [B](https://b.com)")
    assert _list_sources("See https://x.com for more") == "See https://x.com for more"

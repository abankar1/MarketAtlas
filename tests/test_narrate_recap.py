"""Tests for follow-up parsing (narrate) and recap facts (recap)."""
import datetime as dt

from src.ai.narrate import parse_response
from src.ai.recap import summarize_rows


def test_parse_answer_and_followups():
    text, followups = parse_response(
        "<answer>TSLA up 14.6%.</answer>\n<followups>\n- How has TSLA done this year?\n"
        "2. Which tech stocks fell most this week?\n- How has TSLA done this year?\n</followups>"
    )
    assert text == "TSLA up 14.6%."
    assert followups == (
        "How has TSLA done this year?", "Which tech stocks fell most this week?",
    )


def test_parse_plain_text_has_no_followups():
    assert parse_response('"Just the answer"') == ("Just the answer", ())


def test_parse_truncated_followups():
    _, followups = parse_response("<answer>A</answer><followups>\nCompare NVDA and AMD")
    assert followups == ("Compare NVDA and AMD",)


def test_parse_drops_unanswerable_followups():
    _, followups = parse_response(
        "<answer>A</answer><followups>\nWhy is NVDA down 25.6% this month?\n"
        "What news moved TSLA?\nShould I buy AAPL now?\nHow has NVDA done this year?\n"
        "</followups>"
    )
    assert followups == ("How has NVDA done this year?",)


def test_parse_drops_cause_followups():
    _, followups = parse_response(
        "<answer>A</answer><followups>\nAMD volume spike on June 26 — what drove it?\n"
        "What caused the drop?\nIs SNDK's crash tied to a specific event?\n"
        "NVDA 52-week high and low?\n</followups>"
    )
    assert followups == ("NVDA 52-week high and low?",)


def test_long_series_is_summarised_per_symbol():
    import json
    from decimal import Decimal
    from src.ai.narrate import _serialise

    days = [dt.date(2026, 1, 1) + dt.timedelta(days=i) for i in range(30)]
    rows = [(d, "AAA", Decimal(str(10 + i))) for i, d in enumerate(days)]
    rows += [(d, "BBB", Decimal(str(50 - i))) for i, d in enumerate(days)]
    out = json.loads(_serialise(["date", "symbol", "close"], rows))
    aaa = out["series_summary"]["AAA"]["close"]
    assert (aaa["first"], aaa["last"], aaa["high"]) == (10.0, 39.0, 39.0)
    assert out["series_summary"]["BBB"]["close"]["low_date"] == "2026-01-30"


def test_parse_caps_followups_at_three():
    body = "\n".join(f"Question number {i}?" for i in range(6))
    _, followups = parse_response(f"<answer>A</answer><followups>{body}</followups>")
    assert len(followups) == 3


D1, D0 = dt.date(2026, 12, 4), dt.date(2026, 12, 3)


def _row(sym, sector, ret, sp=True, nq=False, dow=False, vol=1e6, avg=1e6):
    return (D1, D0, sym, f"{sym} Inc", sector, sp, nq, dow, 100.0, ret, vol, avg)


def test_recap_facts():
    facts = summarize_rows([
        _row("AAA", "Energy", 2.0),
        _row("BBB", "Energy", -1.0, nq=True),
        _row("CCC", "Utilities", 0.8, vol=5e6),
        _row("DDD", None, None),            # no previous close: dropped
    ])
    assert facts["trading_day"] == "2026-12-04"
    assert facts["stocks"] == 3
    assert (facts["advancers"], facts["decliners"]) == (2, 1)
    assert facts["avg_stock_return_by_index_pct"]["NASDAQ-100"] == -1.0
    assert facts["avg_stock_return_by_index_pct"]["Dow 30"] is None
    assert facts["sectors_best_to_worst"][0]["sector"] == "Utilities"
    assert facts["top_gainers"][0]["symbol"] == "AAA"
    assert facts["top_decliners"][0]["symbol"] == "BBB"
    assert facts["volume_spikes"] == [
        {"symbol": "CCC", "volume_vs_20d_avg": 5.0, "return_pct": 0.8},
    ]


def test_recap_facts_empty():
    assert summarize_rows([]) is None

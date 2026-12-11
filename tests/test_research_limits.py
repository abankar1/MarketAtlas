"""Deep research limits: per visitor, per server per day, and runs at once."""
from types import SimpleNamespace

from src.config import settings
from src.dashboard import ask
from src.dashboard.research_limits import ResearchLimits, visitor_key

LIMITS = {"daily_limit": 10, "visitor_limit": 3, "max_concurrent": 2}


def _run(limits, visitor, today="2026-12-09", **overrides):
    """Start and finish one run; return the refusal message or None."""
    msg = limits.start(visitor, today=today, **{**LIMITS, **overrides})
    if msg is None:
        limits.finish()
    return msg


# ---- who counts as a visitor ----

def test_visitor_is_the_ip_when_the_header_has_one():
    assert visitor_key("203.0.113.7", "s1") == "ip:203.0.113.7"
    assert visitor_key(" 203.0.113.7 , 10.0.0.1", "s1") == "ip:203.0.113.7"


def test_ipv6_counts_by_its_64_block():
    a = visitor_key("2001:db8:1:2::10", "s1")
    b = visitor_key("2001:db8:1:2:ffff::1", "s2")
    assert a == b == "ip:2001:db8:1:2::/64"
    assert visitor_key("2001:db8:1:3::10", "s1") != a
    assert visitor_key("::ffff:203.0.113.7", "s1") == "ip:203.0.113.7"


def test_no_usable_ip_falls_back_to_the_session():
    assert visitor_key(None, "s1") == "session:s1"
    assert visitor_key("", "s1") == "session:s1"
    assert visitor_key("not-an-ip", "s1") == "session:s1"
    assert visitor_key(None, None) == "session:"


def test_ask_tab_reads_the_configured_header(monkeypatch):
    monkeypatch.setattr(ask.st, "context", SimpleNamespace(headers={"X-Real-IP": "198.51.100.4"}))
    monkeypatch.setattr(ask.st, "session_state", {"_session_id": "abc"})
    assert ask._visitor("X-Real-IP") == "ip:198.51.100.4"
    # No header configured: never trust what the browser sent.
    assert ask._visitor("") == "session:abc"


# ---- the limits ----

def test_each_visitor_gets_their_own_daily_allowance():
    limits = ResearchLimits()
    assert [_run(limits, "ip:a") for _ in range(3)] == [None, None, None]
    msg = _run(limits, "ip:a")
    assert msg and "today's 3 Deep research questions" in msg
    assert _run(limits, "ip:b") is None


def test_server_cap_stops_everyone_once_reached():
    limits = ResearchLimits()
    for i in range(4):
        assert _run(limits, f"ip:{i}", daily_limit=4) is None
    msg = _run(limits, "ip:new", daily_limit=4)
    assert msg and "today's limit of 4" in msg


def test_busy_server_refuses_without_counting_the_attempt():
    limits = ResearchLimits()
    assert limits.start("ip:a", today="d", **LIMITS) is None
    assert limits.start("ip:b", today="d", **LIMITS) is None
    msg = limits.start("ip:c", today="d", **LIMITS)
    assert msg and "busy" in msg
    limits.finish()
    # The refused attempt didn't use one of ip:c's three.
    assert [_run(limits, "ip:c", today="d") for _ in range(3)] == [None, None, None]
    assert _run(limits, "ip:c", today="d") is not None


def test_counts_reset_on_a_new_day():
    limits = ResearchLimits()
    for _ in range(3):
        _run(limits, "ip:a", today="2026-12-09")
    assert _run(limits, "ip:a", today="2026-12-09") is not None
    assert _run(limits, "ip:a", today="2026-12-10") is None


def test_finish_never_goes_below_zero():
    limits = ResearchLimits()
    limits.finish()
    assert limits.running == 0


# ---- settings ----

def _settings_from(monkeypatch, cfg):
    monkeypatch.setattr(settings, "_load_from_streamlit_secrets", lambda: None)
    monkeypatch.setattr(settings, "_load_from_env", lambda: None)
    monkeypatch.delenv("MARKET_ATLAS_MODE", raising=False)
    monkeypatch.setattr(settings, "_load_from_file", lambda: dict(cfg))
    return settings.load_settings()


def test_settings_defaults_and_overrides(monkeypatch):
    base = {"db_url": "postgresql://x", "marketdata_token": "t"}
    s = _settings_from(monkeypatch, base)
    assert (s.research_daily_limit, s.research_visitor_limit, s.research_max_concurrent) == (10, 3, 2)
    assert s.client_ip_header == ""
    s = _settings_from(monkeypatch, {
        **base, "research_daily_limit": "4", "research_visitor_limit": "1",
        "research_max_concurrent": "3", "client_ip_header": " X-Real-IP ",
    })
    assert (s.research_daily_limit, s.research_visitor_limit, s.research_max_concurrent) == (4, 1, 3)
    assert s.client_ip_header == "X-Real-IP"


def test_settings_read_the_new_keys_from_env_vars(monkeypatch):
    monkeypatch.setattr(settings, "_load_from_streamlit_secrets", lambda: None)
    monkeypatch.delenv("MARKET_ATLAS_MODE", raising=False)
    for key, value in {
        "DB_URL": "postgresql://x", "MARKETDATA_TOKEN": "t",
        "CLIENT_IP_HEADER": "X-Real-IP", "RESEARCH_VISITOR_LIMIT": "2",
        "RESEARCH_MAX_CONCURRENT": "1",
    }.items():
        monkeypatch.setenv(key, value)
    s = settings.load_settings()
    assert (s.client_ip_header, s.research_visitor_limit, s.research_max_concurrent) == ("X-Real-IP", 2, 1)

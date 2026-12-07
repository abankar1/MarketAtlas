"""Server-wide daily cap on live research runs (the hosted app's spend guard)."""
from src.config import settings
from src.dashboard import ask


def setup_function():
    ask._research_count.clear()


def test_cap_allows_up_to_the_limit_then_refuses():
    assert [ask._check_research_limit(3) for _ in range(3)] == [None, None, None]
    msg = ask._check_research_limit(3)
    assert msg and "today's limit of 3" in msg and "Deep research" in msg


def test_cap_resets_on_a_new_day(monkeypatch):
    ask._research_count["2000-01-01"] = 99
    assert ask._check_research_limit(1) is None
    assert "2000-01-01" not in ask._research_count


def test_setting_defaults_to_ten_and_reads_overrides(monkeypatch):
    base = {"db_url": "postgresql://x", "marketdata_token": "t"}
    monkeypatch.setattr(settings, "_load_from_streamlit_secrets", lambda: None)
    monkeypatch.setattr(settings, "_load_from_env", lambda: None)
    monkeypatch.delenv("MARKET_ATLAS_MODE", raising=False)
    monkeypatch.setattr(settings, "_load_from_file", lambda: dict(base))
    assert settings.load_settings().research_daily_limit == 10
    monkeypatch.setattr(settings, "_load_from_file", lambda: {**base, "research_daily_limit": "4"})
    assert settings.load_settings().research_daily_limit == 4

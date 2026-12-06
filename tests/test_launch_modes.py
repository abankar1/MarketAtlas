"""start.sh launch modes: MARKET_ATLAS_MODE overrides only the local-only keys."""
import pytest

from src.config import settings
from src.config.settings import DEFAULT_LOCAL_MODEL, LAUNCH_MODES, apply_launch_mode

BASE = {
    "db_url": "postgresql://x",
    "marketdata_token": "t",
    "anthropic_model": "claude-haiku-4-5",
    "local_model": "",
    "research_agents": False,
    "research_replay": False,
    "research_record": True,
}


def test_no_mode_changes_nothing():
    assert apply_launch_mode(BASE, None) is BASE
    assert apply_launch_mode(BASE, "  ") is BASE


def test_recorded_turns_on_replay_and_never_records():
    cfg = apply_launch_mode(BASE, "recorded")
    assert cfg["research_agents"] and cfg["research_replay"]
    assert cfg["research_record"] is False
    assert cfg["local_model"] == ""          # everyday path as configured


def test_live_runs_the_team_and_keeps_recording_setting():
    cfg = apply_launch_mode(BASE, "LIVE")
    assert cfg["research_agents"] and not cfg["research_replay"]
    assert cfg["research_record"] is True


def test_local_uses_configured_model_or_the_default():
    assert apply_launch_mode(BASE, "local")["local_model"] == DEFAULT_LOCAL_MODEL
    own = apply_launch_mode({**BASE, "local_model": "llama9"}, "local")
    assert own["local_model"] == "llama9" and not own["research_agents"]


def test_standard_is_as_deployed():
    cfg = apply_launch_mode({**BASE, "local_model": "llama9", "research_agents": True}, "standard")
    assert cfg["local_model"] == "" and not cfg["research_agents"]
    assert not cfg["research_replay"] and not cfg["research_record"]


def test_other_keys_and_the_input_are_untouched():
    before = dict(BASE)
    for mode in LAUNCH_MODES:
        cfg = apply_launch_mode(BASE, mode)
        assert cfg["db_url"] == BASE["db_url"] and cfg["anthropic_model"] == BASE["anthropic_model"]
    assert BASE == before


def test_unknown_mode_is_refused():
    with pytest.raises(RuntimeError, match="recorded, live, local, standard"):
        apply_launch_mode(BASE, "turbo")


def test_load_settings_reads_the_mode(monkeypatch):
    monkeypatch.setattr(settings, "_load_from_streamlit_secrets", lambda: None)
    monkeypatch.setattr(settings, "_load_from_env", lambda: None)
    monkeypatch.setattr(settings, "_load_from_file", lambda: dict(BASE))
    monkeypatch.delenv("MARKET_ATLAS_MODE", raising=False)
    assert settings.load_settings().research_agents is False
    monkeypatch.setenv("MARKET_ATLAS_MODE", "recorded")
    s = settings.load_settings()
    assert s.research_agents and s.research_replay

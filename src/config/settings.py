"""
Application settings — loads config from one of three sources, in priority order:

    1. st.secrets               (.streamlit/secrets.toml — git-ignored)
    2. Environment variables    (the server's /etc/marketatlas/marketatlas.env;
                                 GitHub Actions repo secrets)
    3. configuration.json       (local dev — git-ignored, never committed)

The first source that has a non-empty `db_url` wins. This lets the same code
run locally (JSON file), on the server and in the scheduled GitHub Actions
jobs (env vars) without changes.

Config file location (local only):
    src/config/configuration.json           (git-ignored)
    src/config/configuration.json.example   (safe placeholder, committed)

Required fields:
    db_url              PostgreSQL connection string
    marketdata_token    Marketstack API access key

Optional fields:
    days                Days of history to fetch on incremental updates (default 1000)
    api_sleep_seconds   Delay between Marketstack API calls (default 0.2)
    anthropic_api_key   Anthropic API key for AI sector classification + Ask tab
    anthropic_model     Claude model id for the Ask tab (default "claude-haiku-4-5")
    db_url_readonly     Postgres connection string for the readonly role used
                        by the Ask tab to execute AI-generated SQL
    marketaux_token     Marketaux API key for the per-symbol news feed
    client_ip_header    Header in which a reverse proxy in front of the app
                        passes the visitor's IP (e.g. "X-Real-IP"). The
                        usage log records it once per visit, and the Deep
                        research limits count visitors by it, not by browser
                        session. Set it only when visitors can't reach the
                        app except through that proxy.

Research mode (set locally, or on the server for Deep research; leave unset
in GitHub Actions):
    research_agents     true turns on research mode: "why" questions go to
                        a team of Claude agents with web search (uses
                        claude-agent-sdk, which is in requirements.txt)
    research_model      Claude model for the lead research agent
                        (default "claude-sonnet-5-5")
    research_budget_usd Spend cap per research question (default 1.5)
    research_daily_limit  Live research questions per server per day
                        (default 10); replays of recorded runs don't count
    research_visitor_limit  Live research questions per visitor per day
                        (default 3); see client_ip_header
    research_max_concurrent  Live research runs at once on this server
                        (default 2)

Local-only fields (leave unset on the server and in GitHub Actions):
    local_model         Ollama model for the everyday Ask AI steps, e.g.
                        "qwen3.8:27b". When set, routing, SQL writing and
                        the one-line answers run locally, with no Claude calls.
    local_model_url     Ollama server (default "http://localhost:11434")
    research_record     true saves every live research run as a cassette in
                        tests/cassettes/research, so it can be replayed
    research_replay     true answers research questions from those cassettes
                        instead of calling Claude (free; a question with no
                        recording says so)

Environment variable names (uppercase of each field):
    DB_URL, MARKETDATA_TOKEN, DAYS, API_SLEEP_SECONDS,
    ANTHROPIC_API_KEY, ANTHROPIC_MODEL, DB_URL_READONLY, MARKETAUX_TOKEN,
    CLIENT_IP_HEADER, LOCAL_MODEL, LOCAL_MODEL_URL, RESEARCH_AGENTS,
    RESEARCH_MODEL, RESEARCH_BUDGET_USD, RESEARCH_DAILY_LIMIT,
    RESEARCH_VISITOR_LIMIT, RESEARCH_MAX_CONCURRENT, RESEARCH_RECORD,
    RESEARCH_REPLAY

Usage:
    from src.config.settings import load_settings
    settings = load_settings()
    print(settings.db_url)
"""
from dataclasses import dataclass
from pathlib import Path
import json
import os


# Repo-relative config location:
#   src/config/configuration.json
CONFIG_FILE = Path(__file__).parent / "configuration.json"

# Required + optional field names. Keep in sync with the Settings dataclass.
_FIELDS: tuple[str, ...] = (
    "db_url",
    "marketdata_token",
    "days",
    "api_sleep_seconds",
    "anthropic_api_key",
    "anthropic_model",
    "db_url_readonly",
    "marketaux_token",
    "client_ip_header",
    "local_model",
    "local_model_url",
    "research_agents",
    "research_model",
    "research_budget_usd",
    "research_daily_limit",
    "research_visitor_limit",
    "research_max_concurrent",
    "research_record",
    "research_replay",
)

DEFAULT_LOCAL_MODEL_URL = "http://localhost:11434"
DEFAULT_RESEARCH_MODEL = "claude-sonnet-5-5"
DEFAULT_RESEARCH_BUDGET_USD = 1.5
DEFAULT_RESEARCH_DAILY_LIMIT = 10
DEFAULT_RESEARCH_VISITOR_LIMIT = 3
DEFAULT_RESEARCH_MAX_CONCURRENT = 2
DEFAULT_LOCAL_MODEL = "qwen3.8:27b"

# Launch modes, picked by start.sh and passed in MARKET_ATLAS_MODE. Each one
# overrides only the local-only keys below; everything else comes from the
# config as usual. Unset (the deployed app, GitHub Actions) changes nothing.
LAUNCH_MODES: dict[str, str] = {
    "recorded": "Recorded research runs: \"why\" questions replay saved answers (free)",
    "live": "Live research team: \"why\" questions run the agents (billed)",
    "local": "Local model only: everyday questions on Ollama, no research team",
    "standard": "Standard: as deployed, everyday questions on Claude, no research team",
}


@dataclass(frozen=True)
class Settings:
    db_url: str
    marketdata_token: str
    days: int
    api_sleep_seconds: float
    anthropic_api_key: str = ""           # AI sector classification + Ask tab
    anthropic_model: str = "claude-haiku-4-5"  # Claude model id used by the Ask tab (Haiku — fastest/cheapest tier)
    db_url_readonly: str = ""             # Readonly role for AI-generated SQL
    marketaux_token: str = ""             # News tab headlines
    client_ip_header: str = ""            # proxy header with the visitor's IP
    local_model: str = ""                 # Ollama model for everyday Ask AI steps
    local_model_url: str = DEFAULT_LOCAL_MODEL_URL
    research_agents: bool = False         # "why" questions → Claude research team
    research_model: str = DEFAULT_RESEARCH_MODEL   # lead research agent
    research_budget_usd: float = DEFAULT_RESEARCH_BUDGET_USD
    research_daily_limit: int = DEFAULT_RESEARCH_DAILY_LIMIT
    research_visitor_limit: int = DEFAULT_RESEARCH_VISITOR_LIMIT
    research_max_concurrent: int = DEFAULT_RESEARCH_MAX_CONCURRENT
    research_record: bool = False         # save live research runs as cassettes
    research_replay: bool = False         # answer research from cassettes, no Claude


def _as_bool(value) -> bool:
    """JSON/TOML give a bool; env vars give a string like "true" or "1"."""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _load_from_streamlit_secrets() -> dict | None:
    """
    Try to read config from Streamlit's secrets manager. Returns None if
    Streamlit isn't installed, isn't running, or has no secrets configured.

    Streamlit reads `.streamlit/secrets.toml` (or a host's secrets UI) into
    `st.secrets["key"]`. We accept both flat keys and a `[market_atlas]`
    table for namespacing.
    """
    try:
        import streamlit as st  # noqa: WPS433  (deferred import — optional source)
    except ImportError:
        return None

    # Streamlit raises StreamlitSecretNotFoundError on any access (including
    # `in`) when no secrets.toml exists locally. Wrap the entire read so the
    # function silently falls through to the next source instead of crashing.
    try:
        secrets = st.secrets
        section: dict = {}
        if "market_atlas" in secrets:
            section = dict(secrets["market_atlas"])

        cfg: dict = {}
        for field in _FIELDS:
            if field in section:
                cfg[field] = section[field]
            elif field in secrets:
                cfg[field] = secrets[field]
    except Exception:
        return None

    return cfg if cfg.get("db_url") else None


def _load_from_env() -> dict | None:
    """
    Read config from environment variables. Used by the GitHub Actions
    jobs, where secrets are injected as env vars, and by the server, whose
    systemd unit loads them from /etc/marketatlas/marketatlas.env. Returns
    None if `DB_URL` isn't set — the marker we use to decide that env-based
    config is intentional.
    """
    if not os.environ.get("DB_URL"):
        return None

    cfg: dict = {}
    for field in _FIELDS:
        value = os.environ.get(field.upper())
        if value is not None and value != "":
            cfg[field] = value
    return cfg


def _load_from_file() -> dict:
    if not CONFIG_FILE.exists():
        raise RuntimeError(
            f"Missing config file: {CONFIG_FILE}\n"
            "Create src/config/configuration.json from configuration.json.example,\n"
            "or use .streamlit/secrets.toml or environment variables (DB_URL, ...) instead."
        )

    try:
        with open(CONFIG_FILE, "r") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Invalid JSON in {CONFIG_FILE}: {e}") from e


def apply_launch_mode(cfg: dict, mode: str | None) -> dict:
    """
    Return `cfg` with the local-only keys set for a start.sh launch mode.

        recorded  research team on, answered from the recorded runs
        live      research team on, live runs (billed)
        local     everyday questions on the local model, no research team
        standard  as deployed: no local model, no research team

    The local model stays as configured in recorded and live mode; local mode
    falls back to DEFAULT_LOCAL_MODEL when none is configured. An empty mode
    returns `cfg` unchanged.
    """
    mode = (mode or "").strip().lower()
    if not mode:
        return cfg
    if mode not in LAUNCH_MODES:
        raise RuntimeError(
            f"Unknown MARKET_ATLAS_MODE {mode!r}; use one of: {', '.join(LAUNCH_MODES)}"
        )
    cfg = dict(cfg)
    if mode == "recorded":
        cfg.update(research_agents=True, research_replay=True, research_record=False)
    elif mode == "live":
        cfg.update(research_agents=True, research_replay=False)
    elif mode == "local":
        cfg.update(
            local_model=cfg.get("local_model") or DEFAULT_LOCAL_MODEL,
            research_agents=False, research_replay=False, research_record=False,
        )
    else:  # standard
        cfg.update(
            local_model="", research_agents=False,
            research_replay=False, research_record=False,
        )
    return cfg


def load_settings() -> Settings:
    """
    Load Settings from the first available source: Streamlit secrets, then
    environment variables, then the local JSON file. A launch mode in
    MARKET_ATLAS_MODE (set by start.sh) then overrides the local-only keys.
    """
    cfg = _load_from_streamlit_secrets() or _load_from_env() or _load_from_file()
    cfg = apply_launch_mode(cfg, os.environ.get("MARKET_ATLAS_MODE"))

    try:
        return Settings(
            db_url=cfg["db_url"],
            marketdata_token=cfg["marketdata_token"],
            days=int(cfg.get("days", 1000)),
            api_sleep_seconds=float(cfg.get("api_sleep_seconds", 0.2)),
            anthropic_api_key=cfg.get("anthropic_api_key", "") or "",
            anthropic_model=cfg.get("anthropic_model", "") or "claude-haiku-4-5",
            db_url_readonly=cfg.get("db_url_readonly", "") or "",
            marketaux_token=cfg.get("marketaux_token", "") or "",
            client_ip_header=(cfg.get("client_ip_header", "") or "").strip(),
            local_model=cfg.get("local_model", "") or "",
            local_model_url=cfg.get("local_model_url", "") or DEFAULT_LOCAL_MODEL_URL,
            research_agents=_as_bool(cfg.get("research_agents", False)),
            research_model=cfg.get("research_model", "") or DEFAULT_RESEARCH_MODEL,
            research_budget_usd=float(
                cfg.get("research_budget_usd", "") or DEFAULT_RESEARCH_BUDGET_USD
            ),
            research_daily_limit=int(
                cfg.get("research_daily_limit", "") or DEFAULT_RESEARCH_DAILY_LIMIT
            ),
            research_visitor_limit=int(
                cfg.get("research_visitor_limit", "") or DEFAULT_RESEARCH_VISITOR_LIMIT
            ),
            research_max_concurrent=int(
                cfg.get("research_max_concurrent", "") or DEFAULT_RESEARCH_MAX_CONCURRENT
            ),
            research_record=_as_bool(cfg.get("research_record", False)),
            research_replay=_as_bool(cfg.get("research_replay", False)),
        )
    except KeyError as e:
        raise RuntimeError(f"Missing required config key: {e}") from e

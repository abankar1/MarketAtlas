#!/usr/bin/env bash
# Start the Market Atlas dashboard on this machine.
#
#   ./start.sh                 set up what's missing, then start the dashboard
#   ./start.sh --port 8502     use another port (default 8501)
#   ./start.sh --skip-install  don't check the Python packages
#
# What it does, in order:
#   1. creates .venv with Python 3.12+ if it isn't there;
#   2. checks the config: src/config/configuration.json,
#      .streamlit/secrets.toml or DB_URL in the environment;
#   3. installs requirements.txt, or requirements-research.txt when
#      research_agents is on, whenever those files change;
#   4. when local_model is set, starts Ollama if it isn't running (and stops
#      it again on exit) and checks the model is pulled;
#   5. runs Streamlit.
set -euo pipefail

cd "$(dirname "$0")"

PORT=8501
INSTALL=1
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="${2:?--port needs a number}"; shift 2 ;;
    --skip-install) INSTALL=0; shift ;;
    -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see ./start.sh --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
fail() { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

# 1. Virtual environment ------------------------------------------------------
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  BASE=""
  for c in python3.14 python3.13 python3.12 python3; do
    if command -v "$c" >/dev/null 2>&1 &&
       "$c" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
      BASE="$c"; break
    fi
  done
  [ -n "$BASE" ] || fail "Python 3.12 or newer is needed (e.g. brew install python@3.12)."
  say "Creating .venv with $("$BASE" --version)"
  "$BASE" -m venv .venv
  INSTALL=1
fi

# 2. Config -------------------------------------------------------------------
if [ ! -f src/config/configuration.json ] && [ ! -f .streamlit/secrets.toml ] &&
   [ -z "${DB_URL:-}" ]; then
  fail "No config found. Run:
  cp src/config/configuration.json.example src/config/configuration.json
then fill in db_url, marketdata_token and anthropic_api_key (see readme.md)."
fi

# The settings loader needs the packages, so a first run installs the base set.
if ! "$PY" -c 'import streamlit, psycopg' >/dev/null 2>&1; then
  say "Installing requirements.txt"
  "$PY" -m pip install --quiet --disable-pip-version-check --upgrade pip
  "$PY" -m pip install --quiet --disable-pip-version-check -r requirements.txt
fi

# local_model, local_model_url, research_agents (one per line) from the same
# loader the app uses, so secrets.toml / env / configuration.json agree.
CONFIG="$("$PY" - <<'PY' 2>/dev/null
from src.config.settings import load_settings
s = load_settings()
print(s.local_model or "")
print(s.local_model_url or "")
print("1" if s.research_agents else "0")
PY
)" || fail "Couldn't read the config. Run: $PY -c 'from src.config.settings import load_settings; load_settings()'"
LOCAL_MODEL="$(sed -n 1p <<<"$CONFIG")"
LOCAL_URL="$(sed -n 2p <<<"$CONFIG")"
RESEARCH="$(sed -n 3p <<<"$CONFIG")"

# 3. Packages -----------------------------------------------------------------
REQ=requirements.txt
[ "$RESEARCH" = "1" ] && REQ=requirements-research.txt
if [ "$INSTALL" = "1" ]; then
  STAMP=.venv/.installed
  WANT="$REQ $(cat requirements.txt requirements-research.txt | shasum | cut -c1-12)"
  if [ "$(cat "$STAMP" 2>/dev/null)" != "$WANT" ]; then
    say "Installing $REQ"
    "$PY" -m pip install --quiet --disable-pip-version-check -r "$REQ"
    echo "$WANT" > "$STAMP"
  fi
fi

# 4. Ollama -------------------------------------------------------------------
OLLAMA_PID=""
cleanup() {
  if [ -n "$OLLAMA_PID" ]; then
    say "Stopping the Ollama server this script started"
    kill "$OLLAMA_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

if [ -n "$LOCAL_MODEL" ]; then
  URL="${LOCAL_URL:-http://localhost:11434}"
  if ! curl -fsS --max-time 2 "$URL/api/tags" >/dev/null 2>&1; then
    case "$URL" in
      http://localhost:*|http://127.0.0.1:*)
        command -v ollama >/dev/null 2>&1 ||
          fail "local_model is set but Ollama isn't installed (brew install ollama)."
        LOG="${TMPDIR:-/tmp}/market-atlas-ollama.log"
        say "Starting Ollama (log: $LOG)"
        OLLAMA_HOST="${URL#http://}" ollama serve >"$LOG" 2>&1 &
        OLLAMA_PID=$!
        for _ in $(seq 1 30); do
          curl -fsS --max-time 1 "$URL/api/tags" >/dev/null 2>&1 && break
          sleep 0.5
        done
        curl -fsS --max-time 2 "$URL/api/tags" >/dev/null 2>&1 ||
          fail "Ollama didn't start; see $LOG"
        ;;
      *) fail "Ollama isn't reachable at $URL. Start it there, or clear local_model." ;;
    esac
  fi
  TAGS="$(curl -fsS --max-time 5 "$URL/api/tags" 2>/dev/null || true)"
  if [[ "$TAGS" != *"\"$LOCAL_MODEL\""* ]]; then
    say "Warning: $LOCAL_MODEL isn't pulled yet. Run: ollama pull $LOCAL_MODEL"
  fi
  say "Everyday Ask AI questions: $LOCAL_MODEL on Ollama"
fi
[ "$RESEARCH" = "1" ] && say "Research mode on: \"why\" questions go to the agent team"

# 5. Dashboard ----------------------------------------------------------------
say "Starting the dashboard on http://localhost:$PORT"
"$PY" -m streamlit run src/dashboard/app.py --server.port "$PORT"

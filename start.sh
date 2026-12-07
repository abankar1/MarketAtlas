#!/usr/bin/env bash
# Start the Market Atlas dashboard on this machine.
#
#   ./start.sh                  ask which mode, set up what's missing, start
#   ./start.sh --mode live      skip the question (recorded, live, local, standard)
#   ./start.sh --port 8502      use another port (default 8501)
#   ./start.sh --no-browser     don't open a browser tab
#   ./start.sh --skip-install   don't check the Python packages
#
# Modes (press Enter for the first):
#   recorded  "why" questions replay recorded research runs; free
#   live      "why" questions run the research team live; billed
#   local     everyday questions on the local model (Ollama); no research team
#   standard  as deployed: everyday questions on Claude; no research team
#
# What it does, in order:
#   1. creates .venv with Python 3.12+ if it isn't there;
#   2. checks the config: src/config/configuration.json,
#      .streamlit/secrets.toml or DB_URL in the environment;
#   3. asks for the mode, which overrides only the research and local-model
#      settings for this run (your config file isn't changed);
#   4. installs requirements.txt, or requirements-research.txt for the
#      research modes, whenever those files change;
#   5. when a local model is in use, checks Ollama is installed and the model
#      is downloaded. Ollama itself starts only when the first everyday Ask AI
#      question needs it, and stops when the dashboard does;
#   6. starts Streamlit, runs the first page once in the background, and
#      only then opens the browser, so the page shows up ready.
set -euo pipefail

cd "$(dirname "$0")"

PORT=8501
INSTALL=1
BROWSER=1
MODE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --mode) MODE="${2:?--mode needs a name}"; shift 2 ;;
    --port) PORT="${2:?--port needs a number}"; shift 2 ;;
    --no-browser) BROWSER=0; shift ;;
    --skip-install) INSTALL=0; shift ;;
    -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see ./start.sh --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
fail() { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  fail "Port $PORT is already in use. Stop what's using it, or run: ./start.sh --port $((PORT + 1))"
fi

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

# 3. Mode ---------------------------------------------------------------------
MODES=(recorded live local standard)
if [ -z "$MODE" ]; then
  if [ -t 0 ]; then
    cat <<'MENU'

Which mode should Market Atlas start in?
  1) Recorded research runs  "why" questions replay saved answers; free (default)
  2) Live research team      "why" questions run the AI agents live; billed
  3) Local model only        everyday questions on Ollama; no research team
  4) Standard                as deployed: Claude for everyday questions; no research team

MENU
    read -r -p "Choose 1-4 [1]: " CHOICE || CHOICE=""
    echo
    case "${CHOICE:-1}" in
      1|2|3|4) MODE="${MODES[$((${CHOICE:-1} - 1))]}" ;;
      recorded|live|local|standard) MODE="$CHOICE" ;;
      *) fail "Pick a number from 1 to 4." ;;
    esac
  else
    MODE=recorded
  fi
fi
case "$MODE" in
  recorded|live|local|standard) ;;
  *) fail "Unknown mode '$MODE'; use one of: ${MODES[*]}" ;;
esac
export MARKET_ATLAS_MODE="$MODE"

# The settings loader needs the packages, so a first run installs the base set.
if ! "$PY" -c 'import streamlit, psycopg, websockets' >/dev/null 2>&1; then
  say "Installing requirements.txt (first run; this takes a few minutes)"
  "$PY" -m pip install --quiet --disable-pip-version-check --upgrade pip
  "$PY" -m pip install --quiet --disable-pip-version-check -r requirements.txt
fi

# The settings this mode ends up with, from the same loader the app uses.
CONFIG="$("$PY" - <<'PY' 2>/dev/null
from src.config.settings import load_settings
from pathlib import Path
s = load_settings()
print(s.local_model or "")
print(s.local_model_url or "")
print("1" if s.research_agents else "0")
print("1" if s.anthropic_api_key else "0")
print(len(list(Path("tests/cassettes/research").glob("*.json"))))
PY
)" || fail "Couldn't read the config. Run: $PY -c 'from src.config.settings import load_settings; load_settings()'"
LOCAL_MODEL="$(sed -n 1p <<<"$CONFIG")"
LOCAL_URL="$(sed -n 2p <<<"$CONFIG")"
RESEARCH="$(sed -n 3p <<<"$CONFIG")"
HAS_KEY="$(sed -n 4p <<<"$CONFIG")"
RECORDINGS="$(sed -n 5p <<<"$CONFIG")"

if [ "$MODE" = "live" ] && [ "$HAS_KEY" != "1" ]; then
  fail "Live research needs anthropic_api_key in your config. Pick recorded mode instead."
fi
if [ -z "$LOCAL_MODEL" ] && [ "$HAS_KEY" != "1" ]; then
  say "Warning: no anthropic_api_key and no local model, so Ask AI can't answer everyday questions."
fi

# 4. Packages -----------------------------------------------------------------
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

# 5. Ollama -------------------------------------------------------------------
# Not started here: the app starts it on the first everyday Ask AI question
# and stops it on exit. If the app is killed first, its PID file lets this
# script stop it.
OLLAMA_PIDFILE="$HOME/.cache/market-atlas/ollama.pid"
APP_PID=""
cleanup() {
  if [ -n "$APP_PID" ] && kill -0 "$APP_PID" 2>/dev/null; then
    kill -TERM "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
  if [ -f "$OLLAMA_PIDFILE" ]; then
    OPID="$(cat "$OLLAMA_PIDFILE" 2>/dev/null || true)"
    if [ -n "$OPID" ] && ps -p "$OPID" -o comm= 2>/dev/null | grep -q ollama; then
      say "Stopping the Ollama server the dashboard started"
      kill -TERM "$OPID" 2>/dev/null || true
    fi
    rm -f "$OLLAMA_PIDFILE"
  fi
}
trap cleanup EXIT
trap 'echo; say "Stopping"; exit 130' INT TERM

if [ -n "$LOCAL_MODEL" ]; then
  URL="${LOCAL_URL:-http://localhost:11434}"
  if curl -fsS --max-time 2 "$URL/api/tags" >/dev/null 2>&1; then
    OLLAMA_STATE="already running"
    TAGS="$(curl -fsS --max-time 5 "$URL/api/tags" 2>/dev/null || true)"
    [[ "$TAGS" == *"\"$LOCAL_MODEL\""* ]] && PULLED=1 || PULLED=0
  else
    case "$URL" in
      http://localhost:*|http://127.0.0.1:*)
        command -v ollama >/dev/null 2>&1 ||
          fail "This mode uses a local model, but Ollama isn't installed (brew install ollama)."
        OLLAMA_STATE="starts on the first everyday question"
        PULLED="$("$PY" -c 'import sys
from src.ai.local_server import model_downloaded
print({True: 1, False: 0, None: 1}[model_downloaded(sys.argv[1])])' "$LOCAL_MODEL" 2>/dev/null || echo 1)"
        ;;
      *) fail "Ollama isn't reachable at $URL. Start it there, or pick another mode." ;;
    esac
  fi
  if [ "$PULLED" != "1" ]; then
    say "Warning: $LOCAL_MODEL isn't downloaded yet. Run: ollama serve, then ollama pull $LOCAL_MODEL"
  fi
fi

case "$MODE" in
  recorded) say "Mode: recorded research runs ($RECORDINGS recorded questions, listed on the Ask AI tab)" ;;
  live)     say "Mode: live research team (billed, capped per question by research_budget_usd)" ;;
  local)    say "Mode: local model only" ;;
  standard) say "Mode: standard, as deployed" ;;
esac
if [ -n "$LOCAL_MODEL" ]; then
  say "Everyday Ask AI questions: $LOCAL_MODEL on Ollama ($OLLAMA_STATE)"
else
  say "Everyday Ask AI questions: Claude"
fi

# 6. Dashboard ----------------------------------------------------------------
APP_URL="http://localhost:$PORT"
say "Starting the dashboard"
"$PY" -m streamlit run src/dashboard/app.py \
  --server.port "$PORT" --server.headless true &
APP_PID=$!

READY=0
for _ in $(seq 1 120); do
  kill -0 "$APP_PID" 2>/dev/null || fail "The dashboard stopped while starting; see the messages above."
  if curl -fsS --max-time 1 "$APP_URL/_stcore/health" >/dev/null 2>&1; then READY=1; break; fi
  sleep 0.5
done
[ "$READY" = "1" ] || fail "The dashboard didn't start within a minute."

say "Loading the data once so the first page is ready"
"$PY" -m src.dashboard.warmup --port "$PORT" | sed 's/^/    /'

say "Ready at $APP_URL (press Ctrl+C to stop)"
if [ "$BROWSER" = "1" ]; then
  if command -v open >/dev/null 2>&1; then open "$APP_URL"
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$APP_URL" >/dev/null 2>&1 || true
  fi
fi

wait "$APP_PID"

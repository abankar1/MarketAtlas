#!/usr/bin/env bash
# Deploy the release branch on the server: fetch it, install requirements,
# restart the app and check its health. If the new version doesn't come up,
# go back to the commit that was running.
#
#   sudo /opt/marketatlas/deploy.sh               deploy now
#   sudo /opt/marketatlas/deploy.sh --if-changed  only if release moved (the timer)
#
# Install as /opt/marketatlas/deploy.sh, owned by root, mode 700.
set -euo pipefail

APP=/opt/marketatlas
VENV=$APP/venv
HEALTH=http://127.0.0.1:8501/_stcore/health

cd "$APP/repo"
git fetch -q origin release
current=$(git rev-parse HEAD)
target=$(git rev-parse origin/release)
if [[ "${1:-}" == "--if-changed" && "$current" == "$target" ]]; then
  exit 0
fi

install_and_restart() {
  git reset -q --hard "$1"
  "$VENV/bin/pip" install -q --disable-pip-version-check -r requirements.txt
  "$VENV/bin/python" -m compileall -q src      # the app can't write its own .pyc
  systemctl restart marketatlas
}

healthy() {
  for _ in $(seq 1 45); do
    curl -fsS -o /dev/null "$HEALTH" && return 0
    sleep 2
  done
  return 1
}

install_and_restart "$target"
if healthy; then
  echo "MarketAtlas is running $(git log --oneline -1)"
  exit 0
fi
echo "$(git log --oneline -1) failed its health check; going back to ${current:0:7}" >&2
install_and_restart "$current"
healthy && echo "Back on $(git log --oneline -1)" >&2
exit 1

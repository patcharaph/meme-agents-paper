#!/usr/bin/env bash
# Commit + push reports/daily-summary.json from the VPS using a DEPLOY KEY limited to this repo.
# The deploy key is NOT the wallet key: different file, different purpose, never in .env.
# Cron (host, Asia/Bangkok):  55 23 * * *  /opt/meme-agents/scripts/push_daily_summary.sh >> /var/log/meme-agents-push.log 2>&1
set -euo pipefail

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
DEPLOY_KEY="${DEPLOY_KEY:-$HOME/.ssh/meme_agents_deploy}"
BRANCH="${REPORT_BRANCH:-main}"
cd "$REPO_DIR"

# refresh the file from the running container first (falls back to whatever is on disk)
docker compose exec -T bot python -m meme_agents write-summary >/dev/null 2>&1 || true

export GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
git -c user.name="meme-agents-bot" -c user.email="meme-agents-bot@users.noreply.github.com" \
    pull --rebase --autostash origin "$BRANCH"

# safety net: refuse to push anything that looks like a secret
if grep -RIEq -- '-----BEGIN|PRIVATE KEY|WALLET_PRIVATE_KEY|sk-or-|LINE_CHANNEL_TOKEN' reports/; then
  echo "refusing to push: secret-looking content in reports/" >&2
  exit 1
fi

git add reports/daily-summary.json reports/history/
if git diff --cached --quiet; then
  echo "no report changes"
  exit 0
fi
git -c user.name="meme-agents-bot" -c user.email="meme-agents-bot@users.noreply.github.com" \
    commit -m "report: daily summary $(TZ=Asia/Bangkok date +%F)"
git push origin "HEAD:$BRANCH"

#!/usr/bin/env bash
# Publish reports/daily-summary.json to the `reports` branch using a DEPLOY KEY limited to this repo.
#
# - Works in a SEPARATE clone ($REPORTS_CLONE). It never pulls/rebases the checkout Docker runs from, so code on
#   the VPS only changes when the owner deploys it.
# - The deploy key is NOT the wallet key: different file, different purpose, never in .env.
# - Team bots read: https://github.com/<owner>/meme-agents-paper/blob/reports/reports/daily-summary.json
#
# Cron (non-root user in the docker group, Asia/Bangkok), see README:
#   55 23 * * * REPORT_REMOTE=git@github.com:patcharaph/meme-agents-paper.git bash /opt/meme-agents-paper/scripts/push_daily_summary.sh >> $HOME/meme-agents-push.log 2>&1
set -euo pipefail

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"   # where docker compose runs (read-only for us)
REPORTS_CLONE="${REPORTS_CLONE:-$HOME/meme-agents-reports}"   # owned by the cron user, outside the app checkout
BRANCH="${REPORT_BRANCH:-reports}"
DEPLOY_KEY="${DEPLOY_KEY:-$HOME/.ssh/meme_agents_deploy}"
REMOTE="${REPORT_REMOTE:-$(git -C "$REPO_DIR" remote get-url origin)}"
SKIP_REFRESH="${SKIP_REFRESH:-0}"

if [ -f "$DEPLOY_KEY" ]; then
  export GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
fi
GIT_ID=(-c user.name="meme-agents-bot" -c user.email="meme-agents-bot@users.noreply.github.com")

# 1. refresh the file from the running container (falls back to whatever is on disk)
if [ "$SKIP_REFRESH" != "1" ]; then
  (cd "$REPO_DIR" && docker compose exec -T bot python -m meme_agents write-summary >/dev/null 2>&1) || true
fi
SRC="$REPO_DIR/reports"
[ -f "$SRC/daily-summary.json" ] || { echo "no $SRC/daily-summary.json" >&2; exit 1; }

# 2. refuse to publish anything secret-shaped (checked on the source, before it is copied anywhere)
if grep -RIiEq -- '-----BEGIN|PRIVATE KEY|WALLET_PRIVATE_KEY|LINE_CHANNEL_TOKEN|sk-or-|api-key|apikey|api_key|helius|quicknode|quiknode' "$SRC" \
   || grep -RIEq -- '[1-9A-HJ-NP-Za-km-z]{64,}' "$SRC"; then
  echo "refusing to push: secret-looking content in $SRC" >&2
  exit 1
fi

# 3. separate clone on the reports branch
if [ ! -d "$REPORTS_CLONE/.git" ]; then
  git clone --quiet --no-checkout "$REMOTE" "$REPORTS_CLONE"
  if git -C "$REPORTS_CLONE" ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
    git -C "$REPORTS_CLONE" checkout --quiet -B "$BRANCH" "origin/$BRANCH"
  else
    git -C "$REPORTS_CLONE" checkout --quiet --orphan "$BRANCH"
    git -C "$REPORTS_CLONE" rm -r -q --cached . >/dev/null 2>&1 || true
    find "$REPORTS_CLONE" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
  fi
fi
cd "$REPORTS_CLONE"
if git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
  git fetch --quiet origin "$BRANCH"
  git reset --quiet --hard "origin/$BRANCH"   # this clone only ever holds bot-written reports
fi

# 4. copy, commit, push
mkdir -p reports/history
cp "$SRC/daily-summary.json" reports/daily-summary.json
if [ -f "$SRC/performance.json" ]; then cp "$SRC/performance.json" reports/performance.json; fi
if [ -d "$SRC/history" ]; then cp "$SRC"/history/*.json reports/history/ 2>/dev/null || true; fi
git add reports
if git diff --cached --quiet; then
  echo "no report changes"
  exit 0
fi
git "${GIT_ID[@]}" commit --quiet -m "report: daily summary $(TZ=Asia/Bangkok date +%F)"
git push --quiet origin "HEAD:$BRANCH"
echo "pushed reports to $BRANCH"

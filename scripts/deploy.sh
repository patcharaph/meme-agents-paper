#!/usr/bin/env bash
# One-shot deploy of origin/main on the VPS: backup -> fast-forward pull -> rebuild -> wait until healthy.
# Run as the checkout owner (meme), never root:   sudo -u meme bash /opt/meme-agents-paper/scripts/deploy.sh
# Does NOT touch .env (MODE / keys stay the owner's), and never force-pulls: local changes make it stop.
# If the new build is not healthy in time it prints how to roll back to the previous commit; it does not roll
# back on its own (a failed deploy should be looked at, not hidden).
set -euo pipefail
cd "${REPO_DIR:-$(dirname "$0")/..}"

WAIT_S="${WAIT_S:-180}"
PORT="${PORT:-8000}"

prev=$(git rev-parse --short HEAD)
git fetch -q origin main
new=$(git rev-parse --short origin/main)
if [ "$prev" = "$new" ] && [ "${FORCE:-0}" != "1" ]; then
  echo "already at $new (FORCE=1 to rebuild anyway)"; exit 0
fi
echo "deploying $prev -> $new"
git log --oneline "$prev..$new" | sed 's/^/  /'

bash scripts/backup_db.sh pre-deploy
git merge -q --ff-only origin/main
docker compose up -d --build 2>&1 | tail -3

echo "waiting up to ${WAIT_S}s for the container to be healthy..."
for _ in $(seq 1 $((WAIT_S / 5))); do
  sleep 5
  health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' meme-agents 2>/dev/null || echo missing)
  if [ "$health" = "healthy" ]; then
    echo "healthy: $(curl -fsS "127.0.0.1:$PORT/health" || echo '(health endpoint unreachable)')"
    echo "deployed $new"
    exit 0
  fi
done
echo "NOT healthy after ${WAIT_S}s (status: $health). Last log lines:" >&2
docker logs --tail 30 meme-agents >&2 || true
echo "roll back with:  git checkout $prev && docker compose up -d --build   (then: git checkout main)" >&2
exit 1

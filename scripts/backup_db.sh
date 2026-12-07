#!/usr/bin/env bash
# Consistent SQLite backup of the running bot's DB (sqlite online backup, safe with WAL and a live writer),
# gzipped into $BACKUP_DIR, keeping the newest $KEEP_DAYS days. The backup is taken INSIDE the container (it owns
# data/), then copied out with `docker compose cp`, so the cron user needs no access to data/.
# Usage: backup_db.sh [label]      e.g. backup_db.sh pre-deploy
# Cron (as meme, Asia/Bangkok), see README:
#   15 4 * * * bash /opt/meme-agents-paper/scripts/backup_db.sh >> $HOME/meme-agents-backup.log 2>&1
set -euo pipefail
cd "${REPO_DIR:-$(dirname "$0")/..}"

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
LABEL="${1:-daily}"
TMP=/app/data/.backup-tmp.db
mkdir -p "$BACKUP_DIR"
OUT="$BACKUP_DIR/meme_agents-$(date +%Y%m%d-%H%M%S)-$LABEL.db"

docker compose exec -T bot python - "$TMP" <<'PY'
import os, sqlite3, sys
dst = sys.argv[1]
if os.path.exists(dst):
    os.remove(dst)
src = sqlite3.connect("file:/app/data/meme_agents.db?mode=ro", uri=True)
out = sqlite3.connect(dst)
src.backup(out)
ok = out.execute("pragma integrity_check").fetchone()[0]
out.close()
if ok != "ok":
    sys.exit(f"integrity_check failed: {ok}")
PY
docker compose cp "bot:$TMP" "$OUT"
docker compose exec -T bot rm -f "$TMP"
gzip -f "$OUT"
echo "$(date -Is) backup ok: $OUT.gz ($(du -h "$OUT.gz" | cut -f1))"

# retention: only our own files, never anything else in the directory
find "$BACKUP_DIR" -maxdepth 1 -name 'meme_agents-*.db*' -mtime +"$KEEP_DAYS" -print -delete

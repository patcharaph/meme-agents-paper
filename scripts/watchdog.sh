#!/usr/bin/env bash
# Host-side watchdog for things the app cannot report itself: container down, unhealthy, or restarting in a loop.
# Alerts are deduplicated per kind (ALERT_REPEAT_MINUTES, default 30) so a dead service does not page every 5 min.
# Cron (non-root user in the docker group), see README:
#   */5 * * * * bash /opt/meme-agents-paper/scripts/watchdog.sh >> $HOME/meme-agents-watchdog.log 2>&1
set -uo pipefail
cd "$(dirname "$0")/.."

NAME=meme-agents
STATE_DIR="${STATE_DIR:-$HOME/.meme-agents-watchdog}"
REPEAT_MIN="${ALERT_REPEAT_MINUTES:-30}"
mkdir -p "$STATE_DIR"

alert() {  # alert KIND MESSAGE  (deduplicated per kind)
  local stamp="$STATE_DIR/last_$1" now last
  now=$(date +%s)
  last=$(cat "$stamp" 2>/dev/null || echo 0)
  if [ $((now - last)) -lt $((REPEAT_MIN * 60)) ]; then
    echo "suppressed duplicate alert $1: $2"
    return
  fi
  echo "$now" > "$stamp"
  docker compose run --rm --no-deps -T bot python -m meme_agents alert "$1" "$2" || echo "ALERT (undelivered) $1: $2"
}
clear_alert() { rm -f "$STATE_DIR/last_$1"; }

if ! status=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}}' "$NAME" 2>/dev/null); then
  alert stopped "container $NAME does not exist"
  exit 0
fi
read -r run health restarts <<<"$status"
prev=$(cat "$STATE_DIR/restarts" 2>/dev/null || echo "$restarts")
echo "$restarts" > "$STATE_DIR/restarts"

if [ "$run" != "running" ]; then alert stopped "container $NAME is $run"; else clear_alert stopped; fi
if [ "$health" = "unhealthy" ]; then alert unhealthy "container $NAME is unhealthy (healthcheck failing)"; else clear_alert unhealthy; fi
if [ $((restarts - prev)) -ge 2 ]; then
  alert crash_loop "container $NAME restarted $((restarts - prev)) times in the last 5 minutes"
fi
exit 0

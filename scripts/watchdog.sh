#!/usr/bin/env bash
# Host-side watchdog for things the app cannot report itself: container down, unhealthy, or restarting in a loop.
# Cron (host):  */5 * * * *  /opt/meme-agents/scripts/watchdog.sh >> /var/log/meme-agents-watchdog.log 2>&1
set -uo pipefail
cd "$(dirname "$0")/.."

NAME=meme-agents
STATE_FILE="${STATE_FILE:-/tmp/meme-agents-watchdog.restarts}"
alert() { docker compose run --rm --no-deps -T bot python -m meme_agents alert "$1" "$2" || echo "ALERT (undelivered) $1: $2"; }

if ! status=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}} {{.RestartCount}}' "$NAME" 2>/dev/null); then
  alert stopped "container $NAME does not exist"
  exit 0
fi
read -r run health restarts <<<"$status"
prev=$(cat "$STATE_FILE" 2>/dev/null || echo "$restarts")
echo "$restarts" > "$STATE_FILE"

[ "$run" != "running" ] && alert stopped "container $NAME is $run"
[ "$health" = "unhealthy" ] && alert crash_loop "container $NAME is unhealthy (healthcheck failing)"
if [ $((restarts - prev)) -ge 2 ]; then
  alert crash_loop "container $NAME restarted $((restarts - prev)) times in the last 5 minutes"
fi
exit 0

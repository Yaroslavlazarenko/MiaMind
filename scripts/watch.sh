#!/bin/sh
# Looks at Mia from outside and writes to OWNER_CHAT when she cannot do it herself: she does not start, keeps
# crashing, or the daily backup is missing. Restarts her if she hangs. One message per problem, one when it is over.
#   crontab: */5 * * * * /path/to/scripts/watch.sh /path/to/backups
set -u
backups=${1:-}
cd "$(dirname "$0")/.." || exit 1
state=data/watch.state
value() { sed -n "s/^$1=//p" .env | tail -n 1 | tr -d "\r\"'"; }

look() {
    problem=""
    restarts=0
    for service in $(docker compose config --services 2>/dev/null || echo mongodb bot); do
        id=$(docker compose ps -aq "$service" 2>/dev/null | head -n 1)
        now=$([ -n "$id" ] && docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$id" 2>/dev/null)
        case "$now" in
            "running unhealthy") problem="$problem $service: не отвечает, перезапускаю." ;;
            running*) ;;
            *) problem="$problem $service: не работает (${now:-контейнера нет})." ;;
        esac
        [ "$service" != bot ] || restarts=$(docker inspect --format '{{.RestartCount}}' "$id" 2>/dev/null || echo 0)
    done
}

look
# A container that is being replaced right now is not a problem
[ -z "$problem" ] || { sleep "${WATCH_PAUSE:-25}"; look; }
case "$problem" in *"bot: не отвечает"*) docker compose restart bot >/dev/null 2>&1 ;; esac
case "$problem" in *"music-mcp: не отвечает"*) docker compose restart music-mcp >/dev/null 2>&1 ;; esac

before=$(sed -n 1p "$state" 2>/dev/null)
told=$(sed -n 2p "$state" 2>/dev/null)
[ "$restarts" -lt $((${before:-0} + 3)) ] || problem="$problem bot: падает раз за разом."
if [ -n "$backups" ] && [ -z "$(find "$backups" -name 'mia-*.archive.gz' -mmin -1560 2>/dev/null | head -n 1)" ]; then
    problem="$problem Нет свежей копии базы."
fi

if [ "$problem" != "$told" ]; then
    text="⚠️ Мия:$problem"
    [ -n "$problem" ] || text="✅ Мия снова работает."
    # The token goes through stdin, so that it is not visible in the list of processes
    printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$(value BOT_TOKEN)" |
        curl -sf -m 20 -o /dev/null -K - --data-urlencode "chat_id=$(value OWNER_CHAT)" --data-urlencode "text=$text" || problem=$told
fi
printf '%s\n%s\n' "$restarts" "$problem" > "$state"

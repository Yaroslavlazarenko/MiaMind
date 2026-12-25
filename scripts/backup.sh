#!/bin/sh
# Daily copy of Mia's memory: the database and ./data. Keeps the last 14 copies.
#   crontab: 40 3 * * * /path/to/scripts/backup.sh /path/to/backups
# Restore: gunzip -t FILE && docker compose exec -T mongodb mongorestore --archive --gzip --drop < FILE
set -eu
umask 077
dir=${1:?usage: backup.sh DIRECTORY}
cd "$(dirname "$0")/.."
mkdir -p "$dir"
name="$dir/mia-$(date +%Y%m%d-%H%M%S)"
trap 'rm -f "$name.part"' EXIT
docker compose exec -T mongodb mongodump --quiet --archive --gzip > "$name.part"
gunzip -t "$name.part"
mv "$name.part" "$name.archive.gz"
[ ! -f data/cookies.txt ] || cp -p data/cookies.txt "$dir/cookies.txt"
ls -1t "$dir"/mia-*.archive.gz | tail -n +15 | while read -r old; do rm -f "$old"; done
echo "$(date '+%F %T') saved $name.archive.gz ($(du -h "$name.archive.gz" | cut -f1))"

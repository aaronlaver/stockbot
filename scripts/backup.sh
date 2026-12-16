#!/usr/bin/env bash
# Nightly logical backup of the stockbot database, keeping the most recent 14.
# Cron example (2:30 am):
#   30 2 * * * /path/to/stockbot/scripts/backup.sh >> /path/to/stockbot/backups/backup.log 2>&1
set -euo pipefail

cd "$(dirname "$0")/.."
KEEP=${KEEP:-14}
mkdir -p backups
out="backups/stockbot_$(date +%Y%m%d_%H%M%S).dump"

docker compose exec -T postgis sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$out.tmp"
mv "$out.tmp" "$out"
echo "$(date -Is) wrote $out ($(du -h "$out" | cut -f1))"

ls -1t backups/stockbot_*.dump | tail -n +$((KEEP + 1)) | xargs -r rm --

# Restore:
#   docker compose exec -T postgis sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < backups/<file>.dump

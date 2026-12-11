#!/usr/bin/env bash
# Nightly logical backup of the stockbot database, keeping the most recent 14.
# Cron example (2:30 am):
#   30 2 * * * /path/to/deploy/postgis/backup.sh >> /path/to/deploy/postgis/backups/backup.log 2>&1
set -euo pipefail

cd "$(dirname "$0")"
set -a; source .env; set +a

KEEP=${KEEP:-14}
mkdir -p backups
out="backups/stockbot_$(date +%Y%m%d_%H%M%S).dump"

docker exec stockbot-postgis pg_dump -U "${POSTGRES_USER:-stockbot}" -d "${POSTGRES_DB:-stockbot}" -Fc > "$out.tmp"
mv "$out.tmp" "$out"
echo "$(date -Is) wrote $out ($(du -h "$out" | cut -f1))"

ls -1t backups/stockbot_*.dump | tail -n +$((KEEP + 1)) | xargs -r rm --

# Restore into the running container:
#   docker exec -i stockbot-postgis pg_restore -U stockbot -d stockbot --clean --if-exists < backups/<file>.dump

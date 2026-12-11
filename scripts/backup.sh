#!/usr/bin/env bash
# Резервная копия базы дневника. Запуск из каталога проекта; для cron:
#   15 3 * * * cd /opt/darwin-diary && ./scripts/backup.sh >> backups/backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p backups
file="backups/darwin_$(date +%F_%H%M).dump"
docker compose exec -T db pg_dump -U darwin -d darwin --format=custom > "$file.tmp"
mv "$file.tmp" "$file"
find backups -name 'darwin_*.dump' -mtime +"${KEEP_DAYS:-30}" -delete
echo "$(date -Is) backup ok: $file ($(du -h "$file" | cut -f1))"

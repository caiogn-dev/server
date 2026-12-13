#!/usr/bin/env bash
# 11/11: "Pagamento Confirmado!" de hora em hora (CE-2611118547) — poller + trava no envio
set -euo pipefail
cd "$(dirname "$0")/.."
FILES="apps/stores/tasks.py apps/stores/api/webhooks.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $FILES; do docker cp "$f" "$c:/app/$f"; done
  echo "copiado para $c"
done
docker restart pastita_celery pastita_celery_beat pastita_web >/dev/null
sleep 25
for f in $FILES; do
  echo "$f local=$(md5sum "$f" | cut -c1-8)"
  for c in pastita_web pastita_celery pastita_celery_beat; do
    echo "  $c $(docker exec "$c" md5sum "/app/$f" | cut -c1-8)"
  done
done
docker ps --format '{{.Names}} {{.Status}}' | grep -E "pastita_(web|celery)"

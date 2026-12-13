#!/usr/bin/env bash
# 09/11: fix 35acfb51 — agent confirma etiqueta de loja compartilhada (loop 3x na Elgin)
set -euo pipefail
cd "$(dirname "$0")/.."
for c in pastita_web pastita_celery pastita_celery_beat; do
  docker cp apps/stores/api/views/print_views.py "$c":/app/apps/stores/api/views/print_views.py
  echo "copiado para $c"
done
docker restart pastita_web
sleep 20
docker exec pastita_web grep -c "Q(claimed_by=agent)" /app/apps/stores/api/views/print_views.py
docker ps --format '{{.Names}} {{.Status}}' | grep pastita_web

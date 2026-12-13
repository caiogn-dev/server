#!/usr/bin/env bash
# 11/11: bot mandando lixo (nemotron-3-ultra degenerado) — trava no LangGraphService
set -euo pipefail
cd "$(dirname "$0")/.."
FILES="apps/agents/services/langgraph_service.py apps/agents/services/resposta_do_modelo.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $FILES; do docker cp "$f" "$c:/app/$f"; done
  echo "copiado para $c"
done
docker restart pastita_celery pastita_web >/dev/null
sleep 25
for f in $FILES; do
  echo "$f local=$(md5sum "$f" | cut -c1-8)"
  for c in pastita_web pastita_celery pastita_celery_beat; do
    echo "  $c $(docker exec "$c" md5sum "/app/$f" | cut -c1-8)"
  done
done
docker ps --format '{{.Names}} {{.Status}}' | grep -E "pastita_(web|celery)"
